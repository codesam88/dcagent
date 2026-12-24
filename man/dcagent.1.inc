[EXAMPLES]
.TP
Initialize an account:
.B dcagent init DCACCOUNT:https://nine.testrun.org/new
.TP
Configure the bot:
.B dcagent config displayname "My Agent"
.TP
Run the agent with a socket:
.B dcagent serve \-\-listen\-socket /run/dcagent/dcagent.sock
.TP
Send an alert from a script:
.B echo "alert disk\-usage\-root disk 95% full" | nc \-U /run/dcagent/dcagent.sock
