-- Emit canonical names for files in the live library. Never consult import roots.
local here = arg[0]:match('^(.*)/[^/]*$')
package.path = here .. '/?.lua;' .. package.path
local C = dofile(arg[1])
local U, scan = require('util'), require('scan')
local planner = require('plan').new(C)
planner.strict = true
U.log = function(fmt, ...) io.stderr:write(string.format(fmt, ...), '\n') end
scan.seven_zip = C.seven_zip or scan.seven_zip
local files, bad = scan.walk(C.out .. '/Games')
local candidates = {}
for _, f in ipairs(files) do
  local rel = f.path:sub(#C.out + 2)
  local platform = planner.by_name[(rel:match('^Games/([^/]+)/') or ''):lower()]
  if platform and platform.dats and platform.rename ~= false and not planner.skip_ext[U.ext(f.path)] then
    f.platform, f.rel = platform, rel
    candidates[#candidates + 1] = f
  end
end
scan.hash(candidates, C.state .. '/library-cache', C.jobs, 'standalone games')
for _, f in ipairs(candidates) do
  local hit = planner:match(f, planner:dat_index(f.platform))
  if hit then
    local name = planner.canonical_name(hit, f.path)
    if U.basename(f.path) ~= name then io.write(U.tsv_line('rename', f.rel, name, f.inode, f.size, f.mtime)) end
  else
    io.write(U.tsv_line('no unique DAT match', f.rel, ''))
  end
end
if #bad > 0 then U.log('Held %d paths containing tabs or newlines', #bad) end
