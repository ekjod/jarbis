#!/bin/bash
# Stops Jarbis starting by itself and removes the Jarbis app. Your folder (~/Jarbis: profile, data, passwords) is
# kept; delete it yourself if you want everything gone.   Run:  bash ~/Jarbis/installer/uninstall.sh
LABEL="com.jarbis.app"
launchctl bootout "gui/$(id -u)/$LABEL" >/dev/null 2>&1 || launchctl unload "$HOME/Library/LaunchAgents/$LABEL.plist" 2>/dev/null
rm -f "$HOME/Library/LaunchAgents/$LABEL.plist"
rm -rf "$HOME/Applications/Jarbis.app"
echo "Jarbis is stopped and won't start by itself any more. Your files are still in ${JARBIS_HOME:-$HOME/Jarbis}."
