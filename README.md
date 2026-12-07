# Canberra walk-in centre wait-time watcher

Polls the Canberra Health Services wait-times feed (the data behind
<https://www.canberrahealthservices.act.gov.au/services-and-clinics/services/walk-in-centres-wic>)
every 50–60 seconds, keeps every reading in `data/history.db` (SQLite), and serves a dashboard showing:

- current wait, people waiting, wait per person, treatment time, total time
- history and forecast charts for wait/total time, people waiting, and minutes per person
- the best time to go within the next 3/6/12 hours
- a typical-day profile (average wait by hour, for all days or one weekday)
- all centres side by side, so you can pick the shortest one

## Run

```sh
./run.sh            # or: python3 server.py [--port 8050]
```

Then open <http://localhost:8050>. You only need Python 3.9 or later; there are no other dependencies.
History is collected only while the server runs, so leave it running.

## Deploying with Docker

`deploy.sh` builds the image and runs the container on the machine Docker points at.
History is kept in a Docker volume (`cbr-wait-times-data`), so redeploys don't lose it.

```sh
./deploy.sh           # git pull, build the image, replace the container, wait until it responds
./deploy.sh status    # is it running, is the health check passing, and which build is it?
./deploy.sh logs      # follow the logs
./deploy.sh stop      # stop and remove the container (history is kept)
./deploy.sh help
```

- Builds first, so a failed build leaves the running app untouched. The image is stamped with a build tag
  (`git describe`), shown by `./deploy.sh status`.
- The container restarts automatically, including after a reboot.
- Settings are environment variables: `WT_PORT` (default 8050), `WT_PULL=0` to skip the git pull,
  `WT_NO_CACHE=1` to rebuild from scratch, and `DOCKER_HOST=ssh://user@server WT_HOST=server ./deploy.sh`
  to deploy to another machine. See the top of `deploy.sh` for the full list.
- Outside Docker, set `WAIT_TIMES_DATA=/some/path` to keep the database somewhere other than `data/`.

### First-time setup on Alpine Linux

On a fresh Alpine machine (VM or container), as root:

```sh
sh setup-alpine.sh                                   # from a copy of this repo
WT_REPO=<git url> sh setup-alpine.sh                 # or let it clone the repo to /opt/cbr-wait-times
```

It installs Docker, bash, curl, git and tzdata, sets the timezone (`WT_TZ`, default `Australia/Sydney`),
enables time sync, starts Docker at boot, and runs the first deploy. Safe to re-run.
In a system container such as LXC, enable nesting on the container so Docker can run inside it.
Afterwards, redeploy with `cd /opt/cbr-wait-times && ./deploy.sh` (or wherever the repo is).

## How the forecast works

- **No full day recorded yet:** today's recent trend (last 45 min), damped so it can't run away.
- **Once past days exist:** the typical value for that weekday and 15-minute slot
  (or for that time of day across all days, until 2 or more of the same weekday are recorded).
  Today's gap from typical, right now, fades out over about 90 minutes.
  The shaded band is the day-to-day spread at that time.

It gets meaningfully better after about a week of history.

## Gaps, old data and opening hours

- **Server down:** those readings are missed (the site only shows current values). On restart it
  carries on in the same database. Chart lines break across gaps of more than 20 minutes instead of joining them.
- **Site down or not updating:** the status dot turns red on errors. If the latest reading is more than
  30 minutes old, the page says so, and the forecast starts from the actual time and uses the usual pattern only.
- **Opening hours:** walk-in centres are treated as open 7:30 am to 10 pm (`OPEN_HOURS` in `server.py`).
  Closed hours are shaded on the charts, get no forecast, are never suggested as the best time, and are
  kept out of the typical-day pattern. While a centre is closed, its forecast for after opening uses the pattern only.

## Notes

- *Wait per person* = average wait ÷ people waiting. It's noisy when only 1–2 people are waiting,
  and patients are triaged by urgency, so treat it as a guide.
- The feed also includes the two hospital emergency departments, which are recorded too.
