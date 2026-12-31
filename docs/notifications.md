# Notifications

Part of the [operator contract](operations.md).

`export` can send a short message when the state of a deployment changes. It is for an operator
without a metrics system. It is optional: without a `[notify]` table nothing changes. Only `export`
sends; the controller never does.

## Events

| Event | Active while | Messages |
| --- | --- | --- |
| Budget used up | the remaining allowance is below the reservation of one launch, so [admission](admission.md) allows none | `The launch budget is used up.` and `The launch budget allows a launch again.` |
| Router down | [the configured router](router.md) is not running; only with `aws.router_instance_id` | `The router is not running.` and `The router is running again.` |

Each run compares the current state with the last state that it saved as delivered for the channel,
and sends one message when they differ. Changes in the same run share one message. When a run cannot
read a value, the state is unknown: nothing changes and nothing is sent. The budget event follows the current
commitment, so it can end when a running worker ends below its reserved cost, and start again later.

The message starts with the `deployment` name, and the title is `ci-burst <deployment>`. It holds
no amount, repository name, address or identifier.

## Set up a channel

Configure one or more. Each value is the absolute path of a file that holds one line. A topic
address of ntfy and a key address of Apprise work like passwords, so they are in files too: the
deployment TOML can be world-readable.

```toml
[notify.apprise]
url_file = "/etc/ci-burst/notify/apprise.url"

[notify.ntfy]
url_file = "/etc/ci-burst/notify/ntfy.url"
token_file = "/etc/ci-burst/notify/ntfy.token"  # optional

[notify.pushover]
token_file = "/etc/ci-burst/notify/pushover.token"
user_file = "/etc/ci-burst/notify/pushover.user"
```

| Channel | The files hold | Request |
| --- | --- | --- |
| [Apprise API server](https://github.com/caronc/apprise-api) | `url_file`: `https://<server>/notify/<key>` | `POST` of JSON `title`, `body`, `type` (`warning` when an event starts, else `success`) |
| [ntfy](https://docs.ntfy.sh/publish/) | `url_file`: the topic address; `token_file`: an access token | `POST` of the message, with a `Title` header and `Authorization: Bearer` when there is a token |
| [Pushover](https://pushover.net/api) | `token_file`: the application token; `user_file`: the user or group key | `POST` of the form fields `token`, `user`, `title`, `message` to `https://api.pushover.net/1/messages.json` |

The files follow the rules of a [token file](configuration.md): a regular file, no link, at most
4096 bytes and no world-access bits. They must be readable by the user that runs `export`, in the
controller image uid 10001:

```sh
install -d -m 0755 /etc/ci-burst/notify
install -o root -g 10001 -m 0640 ntfy.url /etc/ci-burst/notify/ntfy.url
```

The shipped `ci-burst-export.service` mounts none of these files. Add one read-only `--volume` for
them to the `podman run` command of your copy of the unit.

An address must use `https`, without user information. A redirect is refused. The host that runs
`export` must reach the service.

## Delivery and failures

A run waits at most 3 seconds for a request, and each run tries each channel at most once. Any `2xx` status is
a delivery. What each channel got is kept in `notify.json` beside the observation record. The next
run makes the same comparison, so a channel that failed gets the message while the state still
differs, and the other channels get no repeat.

Delivery is best effort. A message is a hint, not a record: use the [metrics](observation.md) for a
complete one.

- A state that changes back before a delivery sends nothing.
- A missing or damaged `notify.json` counts as empty, so an active event is sent again.
- When a run delivers a message and then stops, or cannot save the file (`notify_failed`), the next
  run compares with the older saved state. It can repeat the message, or omit a start or an end that
  makes the state equal to the saved one again.

Messages go out after `export` wrote its files. A failure changes neither them nor the exit status.
The shipped unit copies the metrics file for the collector after the command ends, so a slow channel
delays that copy, by at most 9 seconds for three channels.

The run result lists failures in `notify_failures`, with the channel name and one of these codes:

| Code | Meaning |
| --- | --- |
| `NOTIFY_FILE_MISSING` | a configured file does not exist |
| `NOTIFY_FILE_INVALID` | a file breaks the rules above, or does not hold one line without spaces |
| `NOTIFY_URL_REFUSED` | the address is not a plain `https` address |
| `NOTIFY_REDIRECT_REFUSED` | the service answered with a redirect |
| `NOTIFY_STATUS` | the service answered with another status than `2xx` |
| `NOTIFY_TIMEOUT` | no answer within 3 seconds |
| `NOTIFY_UNAVAILABLE` | the request failed in another way, such as a name or TLS error |

The note `notify_failed` means that the run could not handle notifications, for example because it
could not save `notify.json`.

## Test one channel

`export` reads only, so you can run it once on a copy of the configuration that makes the budget
event active:

1. Copy the deployment TOML. Keep only the `[notify.<channel>]` table that you test, and set
   `budget.allowance = "0.01"`. A relative `state.database` must still name the ledger.
2. Run it with output files in an empty directory, so that the real record and `notify.json` stay
   as they are:

   ```sh
   ci-burst export --config test.toml --metrics-file /tmp/notify-test/ci-burst.prom \
       --events-file /tmp/notify-test/events.ndjson --state-file /tmp/notify-test/observed.json
   ```

3. Expect the message `The launch budget is used up.` and no `notify_failures`. Then remove the
   copy and the directory. A second run with the same directory sends nothing.
