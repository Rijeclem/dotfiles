require("full-border"):setup()
require("recycle-bin"):setup()

-- ~/.config/yazi/init.lua
function Linemode:size_and_mtime()
	local time = math.floor(self._file.cha.mtime or 0)
	if time == 0 then
		time = ""
	elseif os.date("%Y", time) == os.date("%Y") then
		time = os.date("%d/%m %H:%M", time)
	else
		time = os.date("%d/%m/%y <<", time)
	end

	local size = self._file:size()
	return string.format("%s %s", size and ya.readable_size(size) or "-", time)
end

-- ~/.config/yazi/init.lua
require("zoxide"):setup({
	update_db = true,
})

Header:children_add(function()
	if ya.uid() ~= 0 then
		return ""
	end
	return ui.Span(" [SUDO] "):fg("red"):bold()
end, 500, Header.LEFT)
