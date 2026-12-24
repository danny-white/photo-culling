-- Unit tests for CullCore.lua (the plugin's pure logic). Lightroom runs Lua 5.1, so run with:
--   lua5.1 lightroom-plugin/tests/test_cullcore.lua
package.path = './lightroom-plugin/AICull.lrplugin/?.lua;../AICull.lrplugin/?.lua;' .. package.path
local C = require 'CullCore'

local passed, failed = 0, 0
local function eq(name, got, want)
    if got == want then
        passed = passed + 1
    else
        failed = failed + 1
        print(string.format('FAIL %s\n  got:  %q\n  want: %q', name, tostring(got), tostring(want)))
    end
end
local NOTE = C.NOTE_PREFIX .. 'DSC05015'

-- parsing ---------------------------------------------------------------------------------
do
    local key, r = C.parseAILine('2026-10-01\tDSC05012.ARW\tYellow\tCull-review|Stars-3\tA caption.\r')
    eq('ai key', key, '2026-10-01/DSC05012.ARW')
    eq('ai label', r.label, 'Yellow')
    eq('ai keywords', #r.keywords, 2)
    eq('ai caption, CRLF stripped', r.caption, 'A caption.')
    eq('ai header skipped', C.parseAILine('#cull-decisions v1'), nil)
    eq('ai blank skipped', C.parseAILine(''), nil)
    eq('ai: missing caption column', C.parseAILine('f\tx.ARW\tYellow\tkw'), nil)
    eq('ai: empty folder', C.parseAILine('\tx.ARW\t\tkw\ttext'), nil)
    eq('ai: a catalog row has too many columns', C.parseAILine('f\tx.ARW\t1\t0\tyou\t'), nil)
    local _, r2 = C.parseAILine('f\tx.ARW\t\t\t')
    eq('ai empty caption', r2.caption, '')
end
do
    local key, d = C.parseDecisionLine('2026-10-01\tDSC05013.ARW\treject\t\t' .. NOTE)
    eq('dec key', key, '2026-10-01/DSC05013.ARW')
    eq('dec reject', d.pick, -1)
    eq('dec no stars', d.stars, nil)
    eq('dec note', d.note, NOTE)
    local _, h = C.parseDecisionLine('f\tx.ARW\tpick\t5\t')
    eq('dec hero stars', h.stars, 5)
    eq('dec hero pick', h.pick, 1)
    eq('dec empty note', h.note, '')
    local _, n = C.parseDecisionLine('f\tx.ARW\tnone\t\t')
    eq('dec none', n.pick, 0)
    eq('dec bad flag', C.parseDecisionLine('f\tx.ARW\tmaybe\t\t'), nil)
    eq('dec header', C.isDecisionsHeader('#cull-decisions v1\r'), true)
    eq('dec not header', C.isDecisionsHeader('2026-10-01\tx'), false)
end

-- Staged merges use the catalog's actual folder, even for a non-date shoot.
do
    eq('HDR extension and suffix ignore case', C.isMergedDng('DSC-HdR.DNG'), true)
    eq('Pano suffix ignores case', C.isMergedDng('mountain-PANO.dNg'), true)
    for _, name in ipairs({ 'DSC.dng', 'DSC-HDR.ARW', 'DSC-stack.dng', 'Pano.dng',
                            'DSC-HDR.dng.bak', '../DSC-HDR.dng', 'sub\\DSC-Pano.dng' }) do
        eq('not a merged file: ' .. name, C.isMergedDng(name), false)
        eq('no staged path: ' .. name, C.stagedMergePath('/in', 'shoot', name), nil)
    end
    eq('year prefix and trailing slash', C.stagedMergePath('/in/', '2026-10-01', 'A-HDR.dng'),
        '/in/merges/2026/2026-10-01/A-HDR.dng')
    eq('misc path', C.stagedMergePath('/in', 'Trip 2026', 'A-Pano.DNG'),
        '/in/merges/misc/Trip 2026/A-Pano.DNG')
    eq('no traversal', C.stagedMergePath('/in', '..', 'A-HDR.dng'), nil)
    eq('no nested folder', C.stagedMergePath('/in', '2026/Trip', 'A-HDR.dng'), nil)
    eq('existing shoot', C.targetFolderPath({ '/Pictures/Trip/A.ARW', '/Pictures/Trip/B.JPG' }), '/Pictures/Trip')
    eq('no shoot', C.targetFolderPath({}), nil)
    eq('ambiguous shoot', C.targetFolderPath({ '/A/Trip/A.ARW', '/B/Trip/B.ARW' }), nil)
end

-- caption: the table in the design doc ------------------------------------------------------
local function merge(...) local c, s, st = C.mergeCaption(...); return c, s, st end
do
    local source = 'Merged into A-HDR.dng'
    local updated = 'Merged into B-Pano.dng'
    local override = 'Merged rejected · kept source RAW(s)'
    eq('source keyword', C.rejectKeyword(source), 'Merged source')
    eq('burst keyword', C.rejectKeyword(NOTE), 'Burst reject')
    eq('override has no keyword', C.rejectKeyword(override), nil)
    eq('unrelated note has no keyword', C.rejectKeyword('My notes'), nil)
    eq('source over existing caption', merge('Mine.', C.YOURS, nil, source), source .. '\nMine.')
    eq('replace source', merge(source .. '\nMine.', C.YOURS, nil, updated), updated .. '\nMine.')
    eq('replace burst', merge(NOTE .. '\nMine.', C.YOURS, nil, source), source .. '\nMine.')
    eq('AI update keeps source', merge(source .. '\nOld.', 'Old.', 'New.', nil), source .. '\nNew.')
    eq('strip source', merge(source .. '\r\nMine.', C.YOURS, nil, ''), 'Mine.')
    eq('keep similar caption', merge('Merged two sunsets.', nil, nil, ''), 'Merged two sunsets.')
    eq('override idempotent', merge(override, nil, nil, override), override)
    eq('override stripped on rescue', merge(override, nil, nil, ''), '')
    for _, case in ipairs({ { 'pick', source }, { 'pick', NOTE }, { 'none', NOTE }, { 'none', '' } }) do
        local note = C.decisionNote({flag = case[1], note = case[2]})
        eq(case[1] .. ' ignores stale reject note', note, '')
        eq(case[1] .. ' clears reject keyword', C.rejectKeyword(note), nil)
    end
    eq('unflagged source keeps its note', C.decisionNote({flag = 'none', note = source}), source)
end
do
    local c, s, st = merge('', nil, 'AI one.', nil, 'keep')
    eq('empty -> written', c, 'AI one.'); eq('empty store', s, 'AI one.'); eq('empty status', st, 'written')

    c, s, st = merge('AI one.', 'AI one.', 'AI one, revised.', nil, 'keep')
    eq('own sentence replaced', c, 'AI one, revised.'); eq('own store', s, 'AI one, revised.'); eq('own status', st, 'replaced')

    c, s, st = merge('AI one. My words.', 'AI one.', 'AI two.', nil, 'keep')
    eq('your text stays', c, 'AI two. My words.'); eq('your text status', st, 'replaced')

    c, s, st = merge('AI one, fixed by me.', 'AI one.', 'AI two.', nil, 'keep')
    eq('edited -> left', c, 'AI one, fixed by me.'); eq('edited store', s, C.YOURS); eq('edited status', st, 'kept_edited')

    c, s, st = merge('AI one.', nil, 'AI one.', nil, 'keep')
    eq('first sync equal -> adopted', st, 'adopted'); eq('adopted store', s, 'AI one.'); eq('adopted caption', c, 'AI one.')

    c, s, st = merge('Old AI text.', nil, 'AI new.', nil, 'keep')
    eq('first sync differs, keep', c, 'Old AI text.'); eq('keep store', s, C.YOURS); eq('keep status', st, 'kept_unknown')

    c, s, st = merge('Old AI text.', nil, 'AI new.', nil, 'replace')
    eq('first sync differs, replace', c, 'AI new.'); eq('replace store', s, 'AI new.'); eq('replace status', st, 'replaced')

    c, s, st = merge('Mine.', C.YOURS, 'AI new.', nil, 'keep')
    eq('yours stays quiet', c, 'Mine.'); eq('yours status', st, 'kept_yours'); eq('yours store', s, C.YOURS)

    c, s, st = merge('', C.YOURS, 'AI new.', nil, 'keep')
    eq('yours cleared -> AI fills', c, 'AI new.'); eq('yours cleared store', s, 'AI new.')

    c, s, st = merge('AI one.', 'AI one.', 'AI one.', nil, 'keep')
    eq('no change', st, 'unchanged'); eq('no change caption', c, 'AI one.')

    c, s, st = merge('AI one.', 'AI one.', nil, nil, 'keep')
    eq('no AI row leaves caption', c, 'AI one.'); eq('no AI row store', s, 'AI one.')
end

-- caption: the burst note line -------------------------------------------------------------
do
    local c = merge('AI one.', 'AI one.', nil, NOTE, 'keep')
    eq('note added above', c, NOTE .. '\nAI one.')

    c = merge('', nil, 'AI one.', NOTE, 'keep')
    eq('note + AI on empty', c, NOTE .. '\nAI one.')

    c = merge('', nil, nil, NOTE, 'keep')
    eq('note alone', c, NOTE)

    c = merge(NOTE .. '\nAI one.', 'AI one.', nil, C.NOTE_PREFIX .. 'DSC05016', 'keep')
    eq('note replaced', c, C.NOTE_PREFIX .. 'DSC05016\nAI one.')

    c = merge(NOTE .. '\nAI one.', 'AI one.', nil, '', 'keep')
    eq('note removed (rescued)', c, 'AI one.')

    c = merge(NOTE .. '\nAI one.', 'AI one.', 'AI two.', nil, 'keep')
    eq('AI updated under the note', c, NOTE .. '\nAI two.')

    c = merge(NOTE, nil, 'AI one.', nil, 'keep')
    eq('AI written under an existing note', c, NOTE .. '\nAI one.')

    c = merge('Burst of joy\nAI one.', 'AI one.', nil, NOTE, 'keep')
    eq('a line that only looks similar is not the note', c, NOTE .. '\nBurst of joy\nAI one.')

    c = merge(NOTE .. '\r\nAI one.', 'AI one.', nil, '', 'keep')
    eq('CRLF after the note', c, 'AI one.')
end

-- replay the 29 Nov caption writes ---------------------------------------------------------
do
    local git = assert(io.popen('git show d4851ee:lightroom-plugin/AICull.lrplugin/CullCore.lua', 'r'))
    local old = assert(loadstring(git:read('*a')))()
    git:close()
    local input = io.open('/mnt/Passport_AICullInbox/applied/20261129-172236-20261129-172022-catalog.tsv', 'r')
    local examples = {}
    local function remember(line)
        local flags = line:match('^[^\t]+\t[^\t]+\t[^\t]+\t[^\t]+\t(.*)$')
        if flags then examples[flags] = line end
    end
    if input then
        eq('29 Nov input header', input:read('*l'), C.CATALOG_HEADER)
        for line in input:lines() do remember(line) end
        input:close()
    else
        print('29 Nov input unavailable. Replaying its five ownership combinations.')
        for _, flags in ipairs({ '\t', 'you\t', 'you\tyou', '\tyou', 'phone\t' }) do
            remember('test\tphoto.jpg\t0\t0\t' .. flags)
        end
    end
    local cases = 0
    local before, after = 'Old AI sentence.', 'Restored AI sentence.'
    local mine = 'My text.  '
    for flags, line in pairs(examples) do
        cases = cases + 1
        local _, parsed = old.parseAILine(line)
        eq('2.3 read ownership columns as a caption', parsed.caption, flags)
        for _, state in ipairs({
            { 'empty', '', nil, after },
            { 'previous AI', before, before, after },
            { 'mixed text', mine .. before .. '  My ending.', before, mine .. after .. '  My ending.' },
            { 'AI after my text', mine .. before, before, mine .. after },
            { 'AI before my text', before .. '  ' .. mine, before, after .. '  ' .. mine },
            { 'own text', mine, nil, mine },
            { 'burst note', NOTE .. '\n' .. before, before, NOTE .. '\n' .. after },
        }) do
            local name, original, previous, expected = unpack(state)
            local broken, junk = old.mergeCaption(original, previous, parsed.caption, nil, 'keep')
            for _, trims in ipairs({ false, true }) do
                local label = string.format('%s %q, trim %s', name, flags, tostring(trims))
                local current = trims and broken:match('^%s*(.-)%s*$') or broken
                local caption, store = C.repairCaption(current, junk, after)
                if name == 'own text' then
                    eq(label .. ' caption write', caption, nil)
                    eq(label .. ' stored field', store, C.YOURS)
                elseif trims and flags == '\t' and (name == 'AI after my text' or name == 'AI before my text') then
                    eq(label .. ' caption write', caption, nil)
                    eq(label .. ' stored field', store, nil)
                else
                    if trims and name == 'AI before my text' then expected = expected:match('^(.-)%s*$') end
                    eq(label .. ' caption write', caption, expected)
                    eq(label .. ' stored field', store, after)
                end
            end
        end
    end
    eq('all 29 Nov ownership combinations replayed', cases, 5)
    eq('trimmed trailing junk alongside my text', C.repairCaption(mine .. 'phone', 'phone\t', after), mine .. after)
    eq('trimmed leading junk alongside my text', C.repairCaption('you  ' .. mine, '\tyou', after), after .. '  ' .. mine)
    eq('burst note keeps its original line ending', C.repairCaption(NOTE .. '\r\nyou', 'you\t', after), NOTE .. '\r\n' .. after)
    local left, store, reason = C.repairCaption('You edited this while at the bayou', 'you\t', after)
    eq('edited caption not written', left, nil)
    eq('edited caption clears the hidden field', store, nil)
    eq('edited caption reason', reason, 'caption no longer matches the junk text')
    eq('ambiguous tabs are left alone', C.repairCaption('My\ttext\t', '\t', after), nil)
    eq('a vanished tab has no replacement position', C.repairCaption('My text.', '\t', after), nil)
    eq('trimmed junk inside a sentence is left alone', C.repairCaption('Here is my phone photo.', 'phone\t', after), nil)
    eq('repair file header', C.isRepairHeader('#caption-repair v1\r'), true)
    eq('repair file requires its own header', C.isRepairHeader(C.CATALOG_HEADER), false)
    eq('repair row rejects an empty caption', C.parseRepairLine('f\tx.ARW\t '), nil)
    eq('repair row rejects a tab in the caption', C.parseRepairLine('f\tx.ARW\tWord\tword'), nil)
    local key, row = C.parseRepairLine('f\tx.ARW\tThe sentence.\r')
    eq('repair row key', key, 'f/x.ARW')
    eq('repair row sentence', row.caption, 'The sentence.')
end

-- flags and stars --------------------------------------------------------------------------
do
    local a, m = C.decideFlag(0, nil, -1)
    eq('unflagged -> set', a, 'set'); eq('unflagged mine', m, -1)
    a, m = C.decideFlag(1, nil, -1)
    eq('your pick kept', a, 'kept'); eq('your pick mine', m, nil)
    a, m = C.decideFlag(-1, -1, 1)
    eq('own reject -> rescued', a, 'set'); eq('rescued mine', m, 1)
    a, m = C.decideFlag(1, -1, -1)
    eq('you changed ours by hand -> kept', a, 'kept')
    a, m = C.decideFlag(-1, nil, -1)
    eq('same flag already', a, 'already'); eq('already does not claim it', m, nil)
    a, m = C.decideFlag(1, nil, 0)
    eq('none never clears your flag', a, 'already')
    a, m = C.decideFlag(-1, -1, 0)
    eq('none clears our flag', a, 'set'); eq('cleared mine', m, nil)
    a = C.decideFlag(nil, nil, 1)
    eq('nil pickStatus counts as unflagged', a, 'set')

    a, m = C.decideStars(0, nil, 5)
    eq('hero on unrated', a, 'set'); eq('hero mine', m, 5)
    a = C.decideStars(2, nil, 5)
    eq('your stars kept', a, 'kept')
    a = C.decideStars(3, nil, nil)
    eq('no hero leaves your stars', a, 'already')
    a, m = C.decideStars(5, 5, nil)
    eq('hero undone clears ours', a, 'set'); eq('hero undone mine', m, nil)
end

eq('receipt line', C.receiptLine('f', 'x.ARW', 'applied'), 'f\tx.ARW\tapplied\t')
eq('catalog: your pick', C.catalogLine('f', 'x.ARW', 1, nil, nil, nil), 'f\tx.ARW\t1\t0\tyou\t')
eq('catalog: phone reject', C.catalogLine('f', 'x.ARW', -1, 0, -1, nil), 'f\tx.ARW\t-1\t0\tphone\t')
eq('catalog: you changed a phone flag', C.catalogLine('f', 'x.ARW', 1, 0, -1, nil), 'f\tx.ARW\t1\t0\tyou\t')
eq('catalog: phone hero', C.catalogLine('f', 'x.ARW', 1, 5, 1, 5), 'f\tx.ARW\t1\t5\tphone\tphone')
eq('catalog: unflagged, your stars', C.catalogLine('f', 'x.ARW', 0, 3, nil, nil), 'f\tx.ARW\t0\t3\t\tyou')

-- Passport's macOS mount table
do
    local mount = C.parsePassportMount
    eq('mount: Bonjour name and guest',
        mount('/dev/disk3s1 on / (apfs, local)\n//guest@SomeHost._smb._tcp.local/Passport on /Volumes/Passport (smbfs, nodev, nosuid, mounted by danny)\n'),
        'smb://SomeHost._smb._tcp.local/Passport')
    eq('mount: empty password',
        mount('//GUEST:@host/Passport on /Volumes/Passport (smbfs, nodev, nosuid)'),
        'smb://host/Passport')
    eq('mount: discard domain, username, and password',
        mount('//WORKGROUP;danny:p%40ss@passport.local/Passport on /Volumes/Passport (smbfs, nodev)'),
        'smb://passport.local/Passport')
    eq('mount: anonymous and IPv6',
        mount('//[fe80::1234]/Passport on /Volumes/Passport (smbfs, nodev)'),
        'smb://[fe80::1234]/Passport')
    eq('mount: host for nc has no IPv6 brackets', C.passportHost('smb://[fe80::1234]/Passport'), 'fe80::1234')
    eq('mount: share spaces are escaped',
        mount('//guest@host/My Photos on /Volumes/Passport (smbfs, nodev)'),
        'smb://host/My%20Photos')
    eq('mount: preserve URL-encoded share',
        mount('//host/Photo%20Share on /Volumes/Passport (smbfs)'), 'smb://host/Photo%20Share')
    eq('mount: other mount point ignored',
        mount('//guest@host/Passport on /Volumes/Passport-1 (smbfs, nodev)'), nil)
    eq('mount: non-SMB mount ignored',
        mount('/dev/disk4s1 on /Volumes/Passport (exfat, local)'), nil)
    eq('mount: a saved URL with credentials is rejected', C.passportHost('smb://user:pass@host/Passport'), nil)
    eq('mount: a host cannot be an nc option', C.passportHost('smb://-host/Passport'), nil)
    eq('mount: a saved share cannot inject AppleScript', C.passportHost('smb://host/Pass"port'), nil)
    eq('mount: nc checks a Bonjour service by its .local name',
        C.reachableHost(C.passportHost('smb://MyCloudEX2Ultra._smb._tcp.local/Passport')), 'MyCloudEX2Ultra.local')
    eq('mount: nc keeps a trailing-dot Bonjour name usable',
        C.reachableHost('MyCloudEX2Ultra._smb._tcp.local.'), 'MyCloudEX2Ultra.local')
    eq('mount: nc uses a plain host as it is', C.reachableHost('passport.local'), 'passport.local')
    eq('mount: nc uses an IPv6 address as it is', C.reachableHost('fe80::1234'), 'fe80::1234')
    local entry = C.mountEntry('/dev/disk3s1 on / (apfs, local)\n//GUEST:@192.168.1.7/Passport on /Volumes/Passport (smbfs, nodev)\n', '/Volumes/Passport')
    eq('mountEntry: finds SMB mount source', entry and entry.source, '//GUEST:@192.168.1.7/Passport')
    eq('mountEntry: finds SMB mount fs', entry and entry.fs, 'smbfs')
    eq('mountEntry: returns nil when unmounted', C.mountEntry('/dev/disk3s1 on / (apfs, local)\n', '/Volumes/Passport'), nil)
    eq('mountEntry: ignores similarly named volume', C.mountEntry('//GUEST:@192.168.1.7/Passport on /Volumes/Passport-1 (smbfs, nodev)\n', '/Volumes/Passport'), nil)
    eq('smbSourceHost: strips credentials and returns IP', C.smbSourceHost('//GUEST:@192.168.1.7/Passport'), '192.168.1.7')
    eq('smbSourceHost: handles Bonjour host', C.smbSourceHost('//guest@SomeHost._smb._tcp.local/Passport'), 'SomeHost._smb._tcp.local')
    eq('smbSourceHost: rejects non-SMB source', C.smbSourceHost('/dev/disk4s1'), nil)
end

-- People fallback to a unique twin only when there is no exact row.
do
    local rows = {
        ['shoot/IMG_1.JPG'] = { names = { 'Alex' } },
        ['shoot/IMG_2.JPG'] = { names = { 'Alex' } },
        ['shoot/IMG_2.ARW'] = { names = {} },
        ['shoot/IMG_3.JPG'] = { names = { 'Alex' } },
        ['shoot/IMG_4.JPG'] = { names = { 'Alex' } },
        ['shoot/IMG_5.JPG'] = { names = { 'Alex' } },
        ['shoot/IMG_6.JPG'] = { names = { 'Sam' } },
        ['shoot/IMG_6.JPEG'] = { names = { 'Alex' } },
        ['shoot/IMG_7.JPG'] = { names = {} },
    }
    local twins = C.peopleTwins(rows, {
        'shoot/img_1.arw', 'other/img_1.arw', 'shoot/IMG_2.ARW',
        'shoot/IMG_3.ARW', 'shoot/IMG_3.jpg', 'other/IMG_4.ARW',
        'shoot/IMG_5.JPG', 'shoot/IMG_5.ARW', 'shoot/IMG_6.ARW', 'shoot/IMG_7.ARW',
    })
    eq('twin: case-insensitive base name', table.concat(twins['shoot/img_1.arw'], '|'), 'Alex')
    eq('twin: even an empty exact row wins', twins['shoot/IMG_2.ARW'], nil)
    eq('twin: ambiguous stem', twins['shoot/IMG_3.ARW'], nil)
    eq('twin: no match outside the folder', twins['other/IMG_4.ARW'], nil)
    eq('twin: an exact catalog match stays on that photo', twins['shoot/IMG_5.ARW'], nil)
    eq('twin: two source rows for one twin combine names', table.concat(twins['shoot/IMG_6.ARW'], '|'), 'Alex|Sam')
    eq('twin: an empty row can clear the twin', #twins['shoot/IMG_7.ARW'], 0)
    eq('twin: multiple catalog photos for a key are ambiguous',
        next(C.peopleTwins(rows, { 'shoot/img_1.arw', 'shoot/img_1.arw' })), nil)
end

-- people.tsv: the rows ------------------------------------------------------------------------
do
    local key, r = C.parsePeopleLine('2026-10-01\tDSC05012.ARW\tAlex|Sam\r')
    eq('people key', key, '2026-10-01/DSC05012.ARW')
    eq('people folder', r.folder, '2026-10-01')
    eq('people file', r.fname, 'DSC05012.ARW')
    eq('people names', table.concat(r.names, ','), 'Alex,Sam')
    local _, empty = C.parsePeopleLine('2026-10-01\tDSC05013.ARW\t')
    eq('people: a row with no names is kept', #empty.names, 0)
    local k2, bare = C.parsePeopleLine('2026-10-01\tDSC05013.ARW')
    eq('people: a row with no third column is kept too', k2, '2026-10-01/DSC05013.ARW')
    eq('people: ... as no names', #bare.names, 0)
    local _, spaced = C.parsePeopleLine('f\tx.ARW\t Alex | sam ||alex|')
    eq('people: trimmed, no empties, one of each case aside', table.concat(spaced.names, ','), 'Alex,sam')
    local _, extra = C.parsePeopleLine('f\tx.ARW\tAlex\tsomething else')
    eq('people: only the third column is names', table.concat(extra.names, ','), 'Alex')
    eq('people header skipped', C.parsePeopleLine('#people v1'), nil)
    eq('people blank skipped', C.parsePeopleLine(''), nil)
    eq('people: no file name', C.parsePeopleLine('f\t\tAlex'), nil)
    eq('people: not a row', C.parsePeopleLine('just words'), nil)
    eq('people header', C.isPeopleHeader('#people v1\r'), true)
    eq('people: the decisions header is not it', C.isPeopleHeader('#cull-decisions v1'), false)
    eq('people: a nil first line (empty file)', C.isPeopleHeader(nil), false)
    eq('people: the other parsers skip the header', C.parseAILine('#people v1') == nil
        and C.parseDecisionLine('#people v1') == nil, true)
end

-- people.tsv: the set stored in the hidden field ------------------------------------------------
do
    eq('set: alphabetical, case aside', C.serializePeopleSet({ 'sam', 'Alex', 'Zoe' }), 'Alex|sam|Zoe')
    eq('set: the same set gives the same string', C.serializePeopleSet({ 'Sam', 'Alex' }), C.serializePeopleSet({ 'Alex', 'Sam' }))
    eq('set: a name once', C.serializePeopleSet({ 'Alex', 'alex' }), 'Alex')
    eq('set: empty clears the field', C.serializePeopleSet({}), nil)
    eq('set: nil too', C.serializePeopleSet(nil), nil)
    eq('set: read back', table.concat(C.parsePeopleSet('Alex|Sam'), ','), 'Alex,Sam')
    eq('set: nothing stored', #C.parsePeopleSet(nil), 0)
    eq('set: an empty string', #C.parsePeopleSet(''), 0)
    eq('differs: same names', C.peopleDiffers({ 'Sam', 'Alex' }, 'Alex|Sam'), false)
    eq('differs: a new name', C.peopleDiffers({ 'Alex', 'Sam' }, 'Alex'), true)
    eq('differs: nothing wanted, nothing set', C.peopleDiffers({}, nil), false)
    eq('differs: nothing wanted, something set', C.peopleDiffers({}, 'Alex'), true)
    eq('differs: something wanted, nothing set', C.peopleDiffers({ 'Alex' }, nil), true)
end

-- people.tsv: what to add and remove -------------------------------------------------------------
do
    local function names(t) return table.concat(t, ',') end
    local add, remove = C.peopleChanges({ 'Alex', 'Sam' }, {}, {})
    eq('first sync: add both', names(add), 'Alex,Sam'); eq('first sync: remove none', names(remove), '')

    add, remove = C.peopleChanges({ 'Alex', 'Sam' }, { 'Alex' }, { 'Alex' })
    eq('a new name is added', names(add), 'Sam'); eq('nothing removed', names(remove), '')

    add, remove = C.peopleChanges({ 'Alex' }, { 'Alex' }, { 'Alex' })
    eq('already there: nothing to add', names(add), ''); eq('still wanted: nothing to remove', names(remove), '')

    add, remove = C.peopleChanges({ 'Alex' }, {}, { 'Alex' })
    eq('you added it by hand: not added again', names(add), ''); eq('... and not removed', names(remove), '')

    add, remove = C.peopleChanges({}, { 'Alex', 'Sam' }, { 'Alex', 'Sam' })
    eq('no longer in the photo: add none', names(add), ''); eq('no longer in the photo: remove what we set', names(remove), 'Alex,Sam')

    add, remove = C.peopleChanges({}, { 'Alex' }, { 'Alex', 'Pat' })
    eq('a keyword we did not set survives', names(remove), 'Alex')

    add, remove = C.peopleChanges({}, {}, { 'Pat' })
    eq('never set by us: never removed', names(remove), '')

    add, remove = C.peopleChanges({}, { 'Alex' }, {})
    eq('we set it, you removed it: nothing left to remove', names(remove), '')

    add, remove = C.peopleChanges({ 'Alex' }, { 'Alex' }, {})
    eq('you removed a wanted keyword: it comes back', names(add), 'Alex')

    add, remove = C.peopleChanges({ 'alex' }, { 'Alex' }, { 'Alex' })
    eq('renamed in case only: not added', names(add), ''); eq('... and the keyword is not removed', names(remove), '')

    add, remove = C.peopleChanges({ 'Alexander' }, { 'Alex' }, { 'Alex' })
    eq('renamed: the new name added', names(add), 'Alexander'); eq('renamed: the old name removed', names(remove), 'Alex')

    add, remove = C.peopleChanges({ 'Alex', 'ALEX' }, {}, {})
    eq('a name once', names(add), 'Alex')

    add, remove = C.peopleChanges(nil, nil, nil)
    eq('nothing at all', #add + #remove, 0)
end

do
    eq('plan: nothing to do', C.peoplePlan({ 'Alex' }, 'Alex', { 'Alex' }), nil)
    eq('plan: nothing wanted, nothing set', C.peoplePlan({}, nil, {}), nil)
    eq('plan: a name that is not ours stays out of it', C.peoplePlan({}, nil, { 'Pat' }), nil)
    local p = C.peoplePlan({ 'Alex', 'Sam' }, nil, {})
    eq('plan: add', table.concat(p.add, ','), 'Alex,Sam'); eq('plan: store', p.store, 'Alex|Sam')
    p = C.peoplePlan({ 'Alex' }, 'Alex', {})
    eq('plan: the keyword is gone, put it back', table.concat(p.add, ','), 'Alex'); eq('plan: store unchanged', p.store, 'Alex')
    p = C.peoplePlan({}, 'Alex', { 'Alex', 'Pat' })
    eq('plan: remove ours', table.concat(p.remove, ','), 'Alex'); eq('plan: field cleared', p.store, nil)
    p = C.peoplePlan({ 'Alex' }, nil, { 'Alex' })
    eq('plan: held by hand, now wanted: nothing to add', #p.add, 0)
    eq('plan: ... remembered, so a later removal is ours', p.store, 'Alex')
    p = C.peoplePlan({}, 'Alex', {})
    eq('plan: set by us, gone by hand, no longer wanted: just forget it', #p.add + #p.remove, 0)
    eq('plan: ... forgotten', p.store, nil)
end

-- The 235 photos the 1 Dec sync marked [yours] while their caption was still 29 Nov junk.
do
    local after = 'A dog runs on the beach.'
    local NOTE = C.NOTE_PREFIX .. 'DSC00001'
    local key, row = C.parseRepairLine('2026-11-25\tDSC1.ARW\t' .. after .. '\tyours-1dec')
    eq('1 Dec: flagged repair row parses', key, '2026-11-25/DSC1.ARW')
    eq('1 Dec: ... and carries the flag', row.yoursJunk, true)
    eq('1 Dec: a plain repair row has no flag', select(2, C.parseRepairLine('f\tx.ARW\t' .. after)).yoursJunk, false)
    eq('1 Dec: an unknown 4th field is refused', C.parseRepairLine('f\tx.ARW\t' .. after .. '\tother'), nil)
    for _, cap in ipairs({ 'you', 'phone', '', '  ', 'you\tyou', 'you you' }) do
        eq('1 Dec: leftover ' .. string.format('%q', cap) .. ' is restored',
            C.repairCaption(cap, C.YOURS, after, true), after)
    end
    eq('1 Dec: the burst note stays', C.repairCaption(NOTE .. '\nyou', C.YOURS, after, true), NOTE .. '\n' .. after)
    local left, store, reason = C.repairCaption('Thank you', C.YOURS, after, true)
    eq('1 Dec: text Danny wrote is left', left, nil)
    eq('1 Dec: ... and stays his', store, C.YOURS)
    eq('1 Dec: ... with a reason', reason, 'caption no longer matches the junk text')
    eq('1 Dec: a [yours] caption without the flag is never touched',
        C.repairCaption('you', C.YOURS, after, false), nil)
    eq('1 Dec: isMarkedYoursJunk needs [yours]', C.isMarkedYoursJunk('you', 'An old AI sentence.'), false)
    local _, _, why = C.repairCaption('you', C.YOURS, '', true)
    eq('1 Dec: no sentence, no change', why, 'no AI sentence')
end

print(string.format('%d passed, %d failed', passed, failed))
os.exit(failed == 0 and 0 or 1)
