--- @since 25.5.31
--- @sync entry

local function entry(st, job)
	local R = rt.mgr.ratio
	job = type(job) == "string" and { args = { job } } or job

	st[1] = st[1] or R[1]
	st[2] = st[2] or R[2]
	st[3] = st[3] or R[3]

	local act, to = string.match(job.args[1] or "", "(.-)-(.+)")
	to = ({ parent = 1, current = 2, preview = 3 })[to]
	if act == "min" then
		st[to] = st[to] == R[to] and 0 or R[to]
	elseif act == "max" then
		local max = st[to] == 65535 and R[to] or 65535
		st[1] = st[1] == 65535 and R[1] or st[1]
		st[2] = st[2] == 65535 and R[2] or st[2]
		st[3] = st[3] == 65535 and R[3] or st[3]
		st[to] = max
	end

	if not st.old then
		st.old = Tab.layout
		Tab.layout = function(self)
			local all = st[1] + st[2] + st[3]
			self._chunks = ui.Layout()
				:direction(ui.Layout.HORIZONTAL)
				:constraints({
					ui.Constraint.Ratio(st[1], all),
					ui.Constraint.Ratio(st[2], all),
					ui.Constraint.Ratio(st[3], all),
				})
				:split(self._area)
		end
	end

	if not act then
		Tab.layout, st.old = st.old, nil
		st[1], st[2], st[3] = nil, nil, nil
	end
	ya.emit("app:resize", {})
end

return { entry = entry }
