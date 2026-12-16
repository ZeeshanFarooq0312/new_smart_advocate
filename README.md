# SmartAdvocate lead poller

Reads changed cases from SmartAdvocate every 60 seconds, keeps the ones that are leads, and
checks each lead again before it may be called. It only reads: it never changes SmartAdvocate.

| File | What it does |
|---|---|
| `poller.py` | Polling, the local lead list, reservations, commands |
| `rules.py` | Is it a lead, and can we call this person? |
| `number_check.py` | Is the phone number on another case or opted out? |
| `sa_client.py` | Login and requests to the SmartAdvocate API |
| `config.json` | Lead statuses and other rule lists |
| `deploy/` | Windows service: [install and update guide](deploy/INSTALL.md) |

Needs Python 3.9 or newer and no other packages. To run it on your own computer, create `.env`:

```
SA_BASE_URL=https://your-server/CaseSyncAPI
SA_PAT=sa_...
```

Then run `python poller.py --check`, and `python poller.py --help` for all commands.
Tests: `python -m unittest test_poller`

Never commit `.env` or `data/`. They hold the access token and real client details.
