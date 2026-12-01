-- dat.lua - load clrmamepro DATs (No-Intro, Redump, headered) into hash indexes.
local U = require('util')
local M = {}

-- Returns { sha1 = {[SHA1]=hit}, crc = {[CRC..':'..size]=hit}, games = {[name]=nroms} }
-- where hit = { game=, rom=, size=, dat= }.
local function record(index, key, hit, strict)
  local prev = index[key]
  if prev == nil then
    index[key] = hit
  elseif strict and prev and (prev.game ~= hit.game or prev.rom ~= hit.rom or prev.dat ~= hit.dat) then
    index[key] = false
  end
end

function M.load(paths, strict)
  local idx = { sha1 = {}, crc = {}, games = {} }
  for _, path in ipairs(paths) do
    local s = U.read(path)
    if not s then
      U.log('!! missing DAT %s', path)
    else
      local dat = U.basename(path):gsub('%.dat$', '')
      for block in ('\n' .. s):gmatch('\ngame %((.-)\n%)') do
        local game = block:match('\n%s*name "(.-)"\n')
        if game then
          local n = 0
          for rom in block:gmatch('rom %( (.-) %)') do
            n = n + 1
            local hit = {
              game = game,
              rom = rom:match('name "(.-)" size') or rom:match('name (%S+)'),
              size = tonumber(rom:match('size (%d+)')),
              dat = dat,
            }
            local sha1 = rom:match('sha1 (%x+)')
            local crc = rom:match('crc (%x+)')
            if sha1 then record(idx.sha1, sha1:upper(), hit, strict) end
            if crc and hit.size then
              local k = crc:upper() .. ':' .. hit.size
              record(idx.crc, k, hit, strict)
            end
          end
          idx.games[dat .. '\0' .. game] = n
        end
      end
    end
  end
  return idx
end

return M
