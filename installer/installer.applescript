-- "Install Jarbis.app" (8 Dec 2026): the Jarbis files travel inside the app (Contents/Resources/jarbis), so it works
-- wherever macOS runs it from. It runs installer/install.sh and says how it went. Nothing to type.
set payload to (POSIX path of (path to me)) & "Contents/Resources/jarbis/"
display dialog "Install Jarbis on this Mac?" & return & return & "It takes a few minutes and needs the internet. Jarbis goes in a folder called Jarbis in your home folder, and starts by itself when you log in." buttons {"Cancel", "Install"} default button "Install" with title "Jarbis"
try
	do shell script "bash " & quoted form of (payload & "installer/install.sh") & " > \"${TMPDIR:-/tmp}/jarbis-install-output.txt\" 2>&1"
	display dialog "Jarbis is installed and running." & return & return & "The Setup page is opening in your browser. Later, open Jarbis from your Applications folder." buttons {"OK"} default button "OK" with title "Jarbis"
on error errMsg
	set detail to do shell script "tail -n 3 \"${TMPDIR:-/tmp}/jarbis-install-output.txt\" 2>/dev/null || true"
	display dialog "The install stopped:" & return & return & detail buttons {"OK"} default button "OK" with icon stop with title "Jarbis"
end try
