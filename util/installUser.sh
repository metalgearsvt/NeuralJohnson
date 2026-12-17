#!/bin/bash
# Sets up a bot folder, or refreshes an existing one.
# Re-run this for every bot after updating /home/ubuntu/markov/code (e.g. git pull):
# git replaces changed files with new ones, which breaks the hard links below and
# leaves the bot running the old code.
echo "Input username: "
read user

dest=/home/ubuntu/markov/$user
mkdir -p $dest

# Per-bot settings: only copy if this bot doesn't have them yet.
[ -f $dest/conf.py ] || cp ../conf.py $dest
[ -f $dest/initializeDatabase.py ] || cp ../initializeDatabase.py $dest

cd $dest
# Shared code: (re)link every .py from /code, except the per-bot settings files.
for f in ../code/*.py; do
	name=$(basename "$f")
	if [ "$name" != "conf.py" ] && [ "$name" != "initializeDatabase.py" ]; then
		ln -f "$f" .
	fi
done
[ -e markovify ] || ln -s ../code/markovify .;
