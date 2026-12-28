# Running

```
bluepowmon check --config /etc/bluepowmon/config.toml
bluepowmon snapshot --config /etc/bluepowmon/config.toml
bluepowmon run --config /etc/bluepowmon/config.toml
```

`check` only says whether `run` would accept the config: exit status 0 if so, otherwise 78 with the same message as `run`. It does not use Bluetooth, the database, its lock or the network, so it can be used while the service is running.

`snapshot` reads every device once and prints the readings. It writes nothing to the devices or the database. A battery accepts only one Bluetooth connection at a time, so only one `snapshot` or `run` can use a database at a time: while the service is running, `snapshot` says so and ends with exit status 75, and so does `run` during a `snapshot`. Stop the service first (`sudo systemctl stop bluepowmon`) and start it again afterwards. If the service is started during a `snapshot`, systemd tries again every 10 s until the `snapshot` has ended.

The lock is on the file `bluepowmon.db.lock` beside the database. The file stays there and does no harm: the lock itself ends with the process, also after a crash. This has not been tried on the Pi yet.

`snapshot --full` also prints every value and setting of each device, decoded where the meaning is known and as raw values otherwise: the battery's data points 1, 30, 50, 70 and 146 and the charger's settings blocks and live registers. It reads only; it writes nothing.

`run` is the service. Under systemd it is started by [the unit](bench-setup.md#7-install-the-unit).
