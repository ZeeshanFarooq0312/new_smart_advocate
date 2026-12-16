# RLA Lead Poller: install guide

This service reads leads from SmartAdvocate every 60 seconds and keeps a local list.
It only reads. It does not change SmartAdvocate and it does not call anyone.

## What you need

- Administrator access on the server (Windows Server 2022)
- Python 3.9 or newer, 64-bit, installed **for all users** (`C:\Program Files\Python3xx`)
- `WinSW-x64.exe`, version 2.12.0, saved in this `deploy` folder:
  https://github.com/winsw/winsw/releases/download/v2.12.0/WinSW-x64.exe
  (the installer checks that it is the right file)
- A SmartAdvocate access token for this server
- Outbound HTTPS (port 443) to `sa.roblevine.com`. No inbound port is needed.

**Before you start:** stop the poller on every other computer.

## Install (first time)

1. Install Git for Windows. Then open PowerShell **as Administrator** and make a folder that only
   administrators can change. This matters, because scripts in it run as administrator:

   ```powershell
   mkdir C:\RLA
   icacls C:\RLA /inheritance:r /grant:r "*S-1-5-18:(OI)(CI)F" "*S-1-5-32-544:(OI)(CI)F"
   cd C:\RLA
   git clone https://github.com/ZeeshanFarooq0312/new_smart_advocate.git source
   ```

   The repository is private. Sign in with a GitHub fine-grained token that can only **read**
   this one repository, not with a personal password.

2. Copy `WinSW-x64.exe` to `C:\RLA\source\deploy`.
3. Run:

   ```powershell
   cd C:\RLA\source\deploy
   powershell -ExecutionPolicy Bypass -File .\install.ps1
   ```

4. Paste the SmartAdvocate access token when asked. It is not shown on the screen.

The installer tests the code and the connection first. It ends with `Installed and polling.`
The first load of older leads takes about one hour.

## Update to the latest version

After new code is pushed to GitHub, run this one command as Administrator:

```powershell
powershell -ExecutionPolicy Bypass -File C:\RLA\source\deploy\update.ps1
```

It gets the new code, runs the tests, replaces the program and starts the service again.
If the tests fail, the old version keeps running. The token and lead list are kept.

To go back to an older version, add `-Version` and the commit ID.

Do not edit files on the server. `config.json` also comes from GitHub; the last one is
kept as `config.previous.json`.

## Where things are

| Item | Location |
|---|---|
| Code from GitHub | `C:\RLA\source` |
| Program | `C:\RLA\LeadPoller` |
| Lead list (names and phone numbers) | `C:\RLA\LeadPoller\data\leads.db` |
| Access token | `C:\RLA\LeadPoller\.env` |
| Logs (no names or phone numbers) | `C:\RLA\LeadPoller\logs` |

Only administrators and the service account can open this folder.
Do not move it to `D:`. On Azure that drive is temporary and can be erased.

## Daily use

Run these in PowerShell as Administrator:

```powershell
Get-Service RLALeadPoller
cd C:\RLA\LeadPoller
& "C:\Program Files\Python313\python.exe" -B poller.py --status
Get-Content logs\RLALeadPoller.err.log -Tail 20
```

`--status` says `OK` or `NOT UP TO DATE`. Its exit code is 0 or 1, so a monitoring tool can use it.
Normal messages are also written to `RLALeadPoller.err.log`; this does not mean there is an error.

## Change the access token

1. Create the new token in SmartAdvocate. Warning: the revoke button there revokes **all** tokens of that user.
2. Open `.env` in Notepad as Administrator, replace the value after `SA_PAT=`, and save.
3. Run `Restart-Service RLALeadPoller`.

## Remove

Run `uninstall.ps1`. Add `-DeleteFiles` to also delete the lead list and token.

## If something is wrong

| Message in the log | What to do |
|---|---|
| `login refused` | The token was revoked, the user is locked, or this server's IP address is not allowed. Fix it, then change the token or restart the service. The service tries only 3 times, so the account is not locked. |
| `connection problem` | Check the network and firewall. The service keeps trying. |
| `rate limited` | Nothing. The service waits and continues. |
| `monthly SmartAdvocate request limit reached` | Ask the SmartAdvocate administrator to raise the limit. The service tries every 6 hours. |
| Windows says `logon failure` when the service starts | A domain policy may block service accounts. Give `NT SERVICE\RLALeadPoller` the right "Log on as a service". |
| `another poller is already running` | Stop the other copy on this server. |
