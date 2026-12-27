# Root action scripts

These example actions need **root** privileges (for example, refreshing the
apt cache). They are installed in `/etc/dcagent/root-actions/` but are **not**
scheduled by dcagent.

Wire them into your own root cron jobs, e.g. under `/etc/cron.d/`:

```cron
0 * * * * root /etc/dcagent/root-actions/security-updates-alert | nc -UN /run/dcagent/dcagent.sock
```

The dcagent agent accepts messages on its socket from root, so the output can
be piped straight in. Do not point the unprivileged dcagent crontab at these
scripts.

See `../actions/` for unprivileged examples that run as the `dcagent` user via
the user crontab.
