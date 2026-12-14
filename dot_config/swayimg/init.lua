-- for Lua to not warn "hl"
---@diagnostic disable: undefined-global

-- General settings
swayimg.text.visible = false
swayimg.text.font = "Jura"

-- Default scaling
swayimg.viewer.default_scale = "fit"

-- Load adjacent images from the same directory
swayimg.imagelist.adjacent = true

-- Gallery colors
swayimg.gallery.window_color = 0xFF2E3440
swayimg.gallery.unselected_color = 0xFF3B4252
swayimg.gallery.selected_color = 0xFF81A1C1
swayimg.gallery.border_color = 0xFF81A1C1

-- Scaling modes
local scale_modes = {
	"optimal",
	"fit",
	"fill",
	"width",
	"height",
	"real",
}

-- Start at fit, matching the default scale
local scale_index = 2

-- =========================================================
-- General navigation
-- =========================================================

-- Quit
swayimg.viewer.on_key("q", function()
	swayimg.exit()
end)

swayimg.gallery.on_key("q", function()
	swayimg.exit()
end)

-- Switch viewer / gallery
swayimg.viewer.on_key("Tab", function()
	swayimg.mode = "gallery"
end)

swayimg.gallery.on_key("Tab", function()
	swayimg.mode = "viewer"
end)

-- Previous / next image
swayimg.viewer.on_key("Left", function()
	swayimg.viewer.open("prev")
end)

swayimg.viewer.on_key("Right", function()
	swayimg.viewer.open("next")
end)

-- Fullscreen
swayimg.viewer.on_key("f", function()
	swayimg.fullscreen = not swayimg.fullscreen
end)

-- =========================================================
-- Viewer: panning
-- =========================================================

local function pan(dx, dy)
	local pos = swayimg.viewer.get_position()
	swayimg.viewer.set_abs_position(pos.x + dx, pos.y + dy)
end

swayimg.viewer.on_key("h", function()
	pan(20, 0)
end)

swayimg.viewer.on_key("Shift+h", function()
	pan(50, 0)
end)

swayimg.viewer.on_key("l", function()
	pan(-20, 0)
end)

swayimg.viewer.on_key("Shift+l", function()
	pan(-50, 0)
end)

swayimg.viewer.on_key("k", function()
	pan(0, 20)
end)

swayimg.viewer.on_key("Shift+k", function()
	pan(0, 50)
end)

swayimg.viewer.on_key("j", function()
	pan(0, -20)
end)

swayimg.viewer.on_key("Shift+j", function()
	pan(0, -50)
end)

-- =========================================================
-- Viewer: rotation and positioning
-- =========================================================

swayimg.viewer.on_key("r", function()
	swayimg.viewer.rotate(90)
end)

swayimg.viewer.on_key("Shift+r", function()
	swayimg.viewer.rotate(270)
end)

-- Center image
swayimg.viewer.on_key("c", function()
	swayimg.viewer.set_fix_position("center")
end)

-- Reset zoom and position
swayimg.viewer.on_key("Ctrl+c", function()
	swayimg.viewer.reset()
end)

-- =========================================================
-- Viewer: zoom
-- =========================================================

local function zoom(amount)
	local scale = swayimg.viewer.scale
	swayimg.viewer.set_abs_scale(math.max(0.1, scale + amount))
end

swayimg.viewer.on_key("Shift+plus", function()
	zoom(0.1)
end)

swayimg.viewer.on_key("Up", function()
	zoom(0.1)
end)

swayimg.viewer.on_key("minus", function()
	zoom(-0.1)
end)

swayimg.viewer.on_key("Down", function()
	zoom(-0.1)
end)

-- Mouse wheel zoom (Swayimg 5.7+)
swayimg.viewer.on_scroll(function(keymod, horizontal, vertical)
	if vertical < 0 then
		zoom(0.1)
	elseif vertical > 0 then
		zoom(-0.1)
	end
end)

-- =========================================================
-- Viewer: scaling modes
-- =========================================================

swayimg.viewer.on_key("s", function()
	scale_index = scale_index + 1

	if scale_index > #scale_modes then
		scale_index = 1
	end

	local mode = scale_modes[scale_index]

	swayimg.viewer.set_fix_scale(mode)
	swayimg.text.status = "Scale: " .. mode
end)

-- =========================================================
-- Viewer: animation
-- =========================================================

-- Next frame
swayimg.viewer.on_key("m", function()
	swayimg.viewer.frame = swayimg.viewer.frame + 1
end)

-- Previous frame
swayimg.viewer.on_key("n", function()
	local frame = swayimg.viewer.frame

	if frame > 0 then
		swayimg.viewer.frame = frame - 1
	end
end)

-- Pause / resume animation
swayimg.viewer.on_key("space", function()
	swayimg.viewer.animation = not swayimg.viewer.animation
end)

-- =========================================================
-- Remove image from list
-- =========================================================

swayimg.viewer.on_key("x", function()
	local img = swayimg.viewer.get_image()

	if img then
		swayimg.imagelist.remove(img.path)
	end
end)

swayimg.gallery.on_key("x", function()
	local img = swayimg.gallery.get_image()

	if img then
		swayimg.imagelist.remove(img.path)
	end
end)

-- =========================================================
-- Metadata toggle
-- =========================================================

local function toggle_text()
	swayimg.text.visible = not swayimg.text.visible
end

swayimg.viewer.on_key("i", toggle_text)
swayimg.gallery.on_key("i", toggle_text)

-- =========================================================
-- Gallery navigation
-- =========================================================

swayimg.gallery.on_key("h", function()
	swayimg.gallery.select("left")
end)

swayimg.gallery.on_key("l", function()
	swayimg.gallery.select("right")
end)

swayimg.gallery.on_key("k", function()
	swayimg.gallery.select("up")
end)

swayimg.gallery.on_key("j", function()
	swayimg.gallery.select("down")
end)

swayimg.gallery.on_key("g", function()
	swayimg.gallery.select("first")
end)

swayimg.gallery.on_key("Shift+g", function()
	swayimg.gallery.select("last")
end)

-- =========================================================
-- Clipboard
-- =========================================================

local function copy_image(image)
	if not image then
		return
	end

	os.execute(string.format("sh -c 'convert %q png:- | wl-copy --type image/png &'", image.path))

	swayimg.text.status = "Image copied to clipboard"
end

swayimg.viewer.on_key("y", function()
	copy_image(swayimg.viewer.get_image())
end)

-- =========================================================
-- Open current image in VLC
-- =========================================================

local function open_in_vlc(mode)
	local img = mode.get_image()

	if not img or not img.path then
		return
	end

	-- Safely escape the filename for the shell
	local path = "'" .. img.path:gsub("'", "'\\''") .. "'"

	-- Launch VLC in the background
	os.execute("vlc " .. path .. " >/dev/null 2>&1 &")

	swayimg.text.status = "Opening in VLC..."
end

swayimg.viewer.on_key("v", function()
	open_in_vlc(swayimg.viewer)
end)

swayimg.gallery.on_key("v", function()
	open_in_vlc(swayimg.gallery)
end)
