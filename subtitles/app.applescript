on run
	startJob(choose file with prompt "选择要加中文字幕的视频" of type {"public.movie"} with multiple selections allowed)
end run

on open theFiles
	startJob(theFiles)
end open

on startJob(theFiles)
	set msg to "这个视频在讲什么？写一句中文就行，不知道就留空。" & linefeed & linefeed & "例: 一个沙特男生直播闲聊，回复观众评论" & linefeed & linefeed & "一次拖了多个视频、内容又不同，也请留空。"
	set r to display dialog msg default answer "" buttons {"取消", "重新翻译", "开始"} default button "开始" cancel button "取消" with title "阿语字幕"
	set args to " --hint " & quoted form of (text returned of r)
	if button returned of r is "重新翻译" then set args to args & " --redo"
	repeat with f in theFiles
		set args to args & " " & quoted form of (POSIX path of (contents of f))
	end repeat
	set body to "#!/bin/bash" & linefeed & "exec bash \"$HOME/Library/Application Support/SubtitleTool/run.sh\"" & args & linefeed
	set d to do shell script "mktemp -d /tmp/subtitle.XXXXXX"
	set c to quoted form of (d & "/run.command")
	do shell script "printf '%s' " & quoted form of body & " > " & c & " && chmod +x " & c & " && open -a Terminal " & c
end startJob
