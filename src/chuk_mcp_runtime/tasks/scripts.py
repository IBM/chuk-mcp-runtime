"""Schema-v1 transitions, with idempotent recovery and ledger-derived quotas."""

TRANSITION = r"""
local journal, ledger, expiry, leases, rate = unpack(KEYS)
local p = cjson.decode(ARGV[1])
local prefix = ARGV[2]
local tm = redis.call('TIME')
local now = tonumber(tm[1])*1000 + math.floor(tonumber(tm[2])/1000)
local function response(reason, record)
    return cjson.encode({reason=reason, record=record, now_ms=now})
end
local function checktype(key, wanted)
    local actual = redis.call('TYPE', key).ok
    if actual ~= 'none' and actual ~= wanted then error('invalid task key type') end
end
checktype(journal, 'hash')
checktype(ledger, 'hash')
checktype(expiry, 'zset')
checktype(leases, 'zset')
checktype(rate, 'hash')
local function recordkey(id) return prefix .. ':task:' .. id end
local function version(key, incomplete_create)
    checktype(key, 'hash')
    local v = redis.call('HGET', key, 'schema_version')
    if redis.call('EXISTS', key) == 1 and v ~= '1' then
        if not (incomplete_create and not v and redis.call('HGET', key, 'ready') == '0') then
            error('unsupported task record version')
        end
    end
end
local function read(key)
    local a = redis.call('HGETALL', key)
    if #a == 0 then return nil end
    local r = {}
    for i=1,#a,2 do r[a[i]] = a[i+1] end
    return r
end
local function apply(id, intent)
    if intent.version ~= 1 then error('unsupported task journal version') end
    local key = recordkey(id)
    version(key, intent.fields and intent.fields.schema_version == '1')
    if not intent.delete and tonumber(intent.expires_ms) <= now then
        intent.delete = true
    end
    if intent.delete then
        redis.call('DEL', key)
        redis.call('HDEL', ledger, id)
        redis.call('ZREM', expiry, id)
        redis.call('ZREM', leases, id)
    else
        -- No partial operation is visible: every operation repairs journals
        -- first, and ready=1 is set only after data and bookkeeping are present.
        redis.call('HSET', key, 'ready', '0')
        local fields = {}
        for k,v in pairs(intent.fields) do
            if k ~= 'ready' then
                fields[#fields+1] = k
                fields[#fields+1] = tostring(v)
            end
        end
        redis.call('HSET', key, unpack(fields))
        redis.call('PEXPIREAT', key, intent.expires_ms)
        redis.call('HSET', ledger, id, cjson.encode({
            version=1, charge=intent.charge, expires_ms=intent.expires_ms
        }))
        redis.call('ZADD', expiry, intent.expires_ms, id)
        if intent.lease_ms and intent.lease_ms > 0 then
            redis.call('ZADD', leases, intent.lease_ms, id)
        else
            redis.call('ZREM', leases, id)
        end
        redis.call('HSET', key, 'ready', '1')
    end
    redis.call('HDEL', journal, id)
end
local function commit(id, fields, charge, expires_ms, lease_ms)
    local intent = {version=1, fields=fields, charge=charge,
                    expires_ms=expires_ms, lease_ms=lease_ms}
    redis.call('HSET', journal, id, cjson.encode(intent))
    apply(id, intent)
end
local function remove(id)
    local intent = {version=1, delete=true}
    redis.call('HSET', journal, id, cjson.encode(intent))
    apply(id, intent)
end
-- Lua errors do not roll back; replay the same absolute, idempotent operation.
local pending = redis.call('HGETALL', journal)
for i=1,#pending,2 do apply(pending[i], cjson.decode(pending[i+1])) end
local function expire_due()
    local ids = redis.call('ZRANGEBYSCORE', expiry, '-inf', now, 'LIMIT', 0, 1000)
    for _,id in ipairs(ids) do
        version(recordkey(id))
        local allocation = redis.call('HGET', ledger, id)
        if not allocation or tonumber(cjson.decode(allocation).expires_ms) <= now then
            remove(id)
        end
    end
end
local function terminal(id, r, status, result, err, message)
    local expires_ms = now + tonumber(r.retention_ms)
    local charge = #result + #err + 65536
    if message == '' then message = r.status_message or '' end
    -- Retain immutable metadata in a finalization journal too: a delayed replay
    -- can outlive the old key TTL without reconstructing an ownerless stub.
    local fields = {}
    for k,v in pairs(r) do if k ~= 'ready' then fields[k] = v end end
    fields.status, fields.result, fields.error = status, result, err
    fields.status_message, fields.updated_ms = message, now
    fields.expires_ms, fields.charge = expires_ms, charge
    commit(id, fields, charge, expires_ms, 0)
end
if p.kind == 'reap' then
    expire_due()
    -- This ledger survives result-key TTL. Rebuild lost indexes and reclaim
    -- allocations without keyspace notifications or separately updated counters.
    local allocations = redis.call('HGETALL', ledger)
    for i=1,#allocations,2 do
        local id, allocation = allocations[i], cjson.decode(allocations[i+1])
        if allocation.version ~= 1 then error('unsupported allocation version') end
        version(recordkey(id))
        if tonumber(allocation.expires_ms) <= now then
            remove(id)
        else
            redis.call('ZADD', expiry, allocation.expires_ms, id)
            if redis.call('HGET', recordkey(id), 'status') == 'working' then
                redis.call('ZADD', leases,
                    tonumber(redis.call('HGET', recordkey(id), 'lease_ms')), id)
            else
                redis.call('ZREM', leases, id)
            end
        end
    end
    local count = 0
    local ids = redis.call('ZRANGEBYSCORE', leases, '-inf', now, 'LIMIT', 0, 1000)
    for _,id in ipairs(ids) do
        local key = recordkey(id)
        version(key)
        local r = read(key)
        if r and r.ready == '1' and r.status == 'working'
           and tonumber(r.lease_ms) <= now then
            terminal(id, r, 'failed', '',
                '{"code":-32603,"message":"Task worker interrupted; outcome uncertain",'
                .. '"data":{"reason":"worker_lost"}}',
                'Worker interrupted; execution was not replayed')
            count = count + 1
        end
    end
    return cjson.encode({reason='ok', count=count, now_ms=now})
end
local id = p.task_id
local key = recordkey(id)
version(key)
local r = read(key)
if r and tonumber(r.expires_ms) <= now then remove(id); r = nil end
if p.kind == 'create' then
    if r then
        if r.token == p.token and r.instance_id == p.instance_id and r.ready == '1' then
            return response('ok', r)
        end
        return response('conflict')
    end
    expire_due()
    local used = 0
    for _,v in ipairs(redis.call('HVALS', ledger)) do
        local a = cjson.decode(v)
        if a.version ~= 1 then error('unsupported allocation version') end
        used = used + tonumber(a.charge)
    end
    if redis.call('HLEN', ledger) >= p.max_records or used + p.reservation > p.max_store_bytes then
        return response('storage_capacity')
    end
    local second = math.floor(now/1000)
    local old_second = tonumber(redis.call('HGET', rate, 'second'))
    local count = old_second == second and tonumber(redis.call('HGET', rate, 'count')) or 0
    if count >= p.max_creations_per_second then return response('rate_limit') end
    local deadline = now + p.timeout_ms
    local lease = now + p.lease_ms
    local expires_ms = deadline + p.retention_ms
    local fields = {schema_version='1', task_id=id, owner=p.owner,
        instance_id=p.instance_id, token=p.token, status='working',
        created_ms=now, updated_ms=now, deadline_ms=deadline, lease_ms=lease,
        expires_ms=expires_ms, retention_ms=p.retention_ms, charge=p.reservation,
        started='0', cancel_requested='0', status_message='', result='', error=''}
    redis.call('HSET', rate, 'second', second, 'count', count+1)
    redis.call('EXPIRE', rate, 2)
    commit(id, fields, p.reservation, expires_ms, lease)
    return response('ok', read(key))
end
if not r then return response('not_found') end
if r.ready ~= '1' then return response('incomplete') end
if p.kind == 'confirm' then
    local a = redis.call('HGET', ledger, id)
    if r.token ~= p.token or r.instance_id ~= p.instance_id or not a
       or tonumber(cjson.decode(a).charge) ~= tonumber(r.charge) then
        return response('incomplete')
    end
    return response('ok', r)
end
if p.kind == 'get' or p.kind == 'cancel' or p.kind == 'update' then
    if r.owner ~= '' and r.owner ~= p.owner then return response('not_found') end
    if p.kind == 'cancel' and r.status == 'working' then
        commit(id, {cancel_requested='1', updated_ms=now}, tonumber(r.charge),
               tonumber(r.expires_ms), tonumber(r.lease_ms))
        r = read(key)
    end
    return response('ok', r)
end
if r.token ~= p.token or r.instance_id ~= p.instance_id then return response('lease_lost') end
if r.status ~= 'working' then return response('terminal', r) end
if tonumber(r.lease_ms) <= now then
    return response('lease_lost')
end
if tonumber(r.deadline_ms) <= now and p.kind ~= 'finish' then
    return response('lease_lost')
end
if p.kind == 'start' then
    if r.started == '1' then return response('already_started') end
    if r.cancel_requested == '1' then return response('cancelled', r) end
    commit(id, {started='1'}, tonumber(r.charge), tonumber(r.expires_ms), tonumber(r.lease_ms))
elseif p.kind == 'renew' then
    local lease = now + p.lease_ms
    commit(id, {lease_ms=lease}, tonumber(r.charge), tonumber(r.expires_ms), lease)
elseif p.kind == 'progress' then
    commit(id, {status_message=p.message, updated_ms=now}, tonumber(r.charge),
           tonumber(r.expires_ms), tonumber(r.lease_ms))
elseif p.kind == 'finish' then
    if p.status ~= 'completed' and p.status ~= 'failed' and p.status ~= 'cancelled' then
        error('invalid terminal status')
    end
    if p.status == 'completed' and p.result == '' then error('missing result') end
    if p.status == 'failed' and p.error == '' then error('missing error') end
    terminal(id, r, p.status, p.result, p.error, p.message)
else
    error('unknown task operation')
end
return response('ok', read(key))
"""
