local mp = require "mp"
local options = require "mp.options"

local opts = { live_url = "" }
options.read_options(opts, "sports_rewind")
if opts.live_url == "" then
    return
end

local base = opts.live_url:gsub("%.m3u8$", "")
local reload_id = 0
local rewound = false
local first_file = true

local function play(url, label, from_history)
    rewound = from_history
    reload_id = reload_id + 1
    mp.commandv("loadfile", url .. "?sports_rewind_reload=" .. reload_id, "replace")
    mp.set_property_bool("pause", false)
    mp.osd_message(label, 2)
end

mp.register_event("file-loaded", function()
    if first_file then
        first_file = false
        mp.osd_message("Alt+r rewind  |  Alt+Home oldest  |  Alt+l live", 4)
    end
end)

mp.register_event("end-file", function(event)
    if rewound and event.reason == "error" then
        play(opts.live_url, "Rewind unavailable. Returning to live.", false)
    end
end)

mp.add_key_binding("Alt+r", "sports-rewind", function()
    play(base .. "/rewind.m3u8", "Rewinding about 30 seconds", true)
end)

mp.add_key_binding("Alt+HOME", "sports-oldest", function()
    play(base .. "/oldest.m3u8", "Jumping to the oldest saved point", true)
end)

mp.add_key_binding("Alt+l", "sports-live", function()
    play(opts.live_url, "Live", false)
end)
