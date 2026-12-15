--[[
  Minimal pure-Lua JSON encoder for the remote-sync callbacks. No external dependencies.
  Sequences become arrays (an empty table too), other tables objects with keys sorted; nil
  fields are simply absent, and non-finite numbers become null.
]]

local JsonEncode = {}

local ESCAPE_MAP = {
    ['"']  = '\\"',
    ['\\'] = '\\\\',
    ['\b'] = '\\b',
    ['\f'] = '\\f',
    ['\n'] = '\\n',
    ['\r'] = '\\r',
    ['\t'] = '\\t',
}

local function escapeString(str)
    local escaped = str:gsub('[%z\1-\31\\"]', function(ch)
        return ESCAPE_MAP[ch] or string.format('\\u%04x', string.byte(ch))
    end)
    return '"' .. escaped .. '"'
end

local function isArray(tbl)
    local count, maxIndex = 0, 0
    for k in pairs(tbl) do
        if type(k) ~= 'number' or k < 1 or math.floor(k) ~= k then return false end
        if k > maxIndex then maxIndex = k end
        count = count + 1
    end
    return count == maxIndex
end

local function encodeValue(val)
    local t = type(val)
    if val == nil then
        return 'null'
    elseif t == 'boolean' then
        return val and 'true' or 'false'
    elseif t == 'number' then
        if val ~= val or val == math.huge or val == -math.huge then return 'null' end
        if val == math.floor(val) and math.abs(val) < 1e15 then return string.format('%d', val) end
        return string.format('%.14g', val)
    elseif t == 'string' then
        return escapeString(val)
    elseif t == 'table' then
        if isArray(val) then
            local parts = {}
            for i = 1, #val do parts[i] = encodeValue(val[i]) end
            return '[' .. table.concat(parts, ',') .. ']'
        end
        local keys = {}
        for k in pairs(val) do
            if type(k) == 'string' then keys[#keys + 1] = k end
        end
        table.sort(keys)
        local parts = {}
        for _, k in ipairs(keys) do parts[#parts + 1] = escapeString(k) .. ':' .. encodeValue(val[k]) end
        return '{' .. table.concat(parts, ',') .. '}'
    end
    return escapeString(tostring(val))
end

function JsonEncode.encode(value)
    return encodeValue(value)
end

return JsonEncode
