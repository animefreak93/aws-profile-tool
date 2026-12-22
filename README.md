# awstool

Create, browse and back up AWS CLI profiles from IAM Identity Center (IDC, formerly AWS SSO).

Give it an IDC link. It logs in, finds every account you can access, and adds one profile per account to your
AWS config. If you run it again, it adds only the accounts that are new.

- One Python file, no pip packages
- Works on Windows and Linux; written for macOS too, but not tested there
- Menus with arrow keys, or plain commands for scripts

## Requirements

- Python 3.8 or newer
- AWS CLI v2, for logging in and for `list --check`

## Install

```sh
git clone https://github.com/animefreak93/aws-profile-tool.git
cd aws-profile-tool
python awsprofiles.py install
```

Use `python3` on Linux and macOS. Open a new terminal, then run `awstool`.

`install` adds the `awstool` command for your user only. It points to this folder, so keep the folder where it is,
or run `install` again after you move it. To remove the command, run `awstool install --remove`.

You can also skip this step and run `python awsprofiles.py` directly.

## Quick start

1. Run `awstool` and choose **Add / sync**.
2. Enter a short session name, such as `mycompany`, then the IDC link and its region.
3. Log in through the browser and check the list of profiles.
4. Use a profile: `aws s3 ls --profile mycompany-prod-admin`

Profiles are named `<session>-<account name>-admin`. If an account has no admin permission set, the tool asks which
one to use and what the name should end with.

## Commands

Run `awstool` with no command to open the menu. Add `--help` to any command to see all its options.

| Command | What it does |
|---|---|
| `awstool add` | Create profiles from an IDC, or add its new accounts. `--dry-run` shows the plan only |
| `awstool list [text]` | Show profiles in groups. `--check` tests them against AWS, `--json` is for scripts |
| `awstool explore` | Browse profiles interactively |
| `awstool renew [session]` | Renew login tokens. The browser opens only when it is needed |
| `awstool edit NAME` | Change a profile's name or region |
| `awstool delete NAME` | Delete profiles, or a whole IDC with `--group SESSION` |
| `awstool backup [PLACE]` | Save the AWS config to one zip file |
| `awstool restore [FILE]` | Bring the config back from a backup |
| `awstool install` | Set up the `awstool` command |

### Explorer keys

| Key | Action |
|---|---|
| Up / Down, PgUp / PgDn, Home / End | Move |
| Enter or Right | Open |
| Esc or Left | Go back |
| `/` | Search |
| `s` | Sync: add new accounts from the IDC |
| `r` | Renew the login token |
| `c` | Copy the profile name |
| `e` | Edit the name or region |
| `d` | Delete |
| `q` | Quit |

The bottom line of each page shows the keys that work there.

### Servers without a browser

Over SSH, login shows a link and a code. Open the link on any computer, check that the code matches, and approve it.
To force this anywhere, use `awstool renew SESSION --device-code`.

## Moving to a new computer

**On the old computer**, run `awstool backup` and choose **Config and awstool**. Copy the zip file to a USB drive or
cloud storage.

**On the new computer**, install Python and AWS CLI v2, extract the zip, and run this in the extracted folder:

```sh
python awsprofiles.py restore "path/to/the-backup.zip"
python awsprofiles.py renew
```

If the computer already has AWS profiles, the tool asks what to do:

| Choice | Result |
|---|---|
| **Cancel** | Nothing changes |
| **Add missing** (`--merge`) | Adds only what is not there yet. Existing profiles stay as they are |
| **Replace** (`--replace`) | Makes the config the same as the backup. Profiles that are not in the backup are removed |

> **Backups are not encrypted.** They include your `credentials` file if you have one, so they can hold access keys.
> Use `--no-keys` to leave that file out. Login tokens are never included.

## Safety

- Before each change, the current config is saved next to it as `config.bak-<date>-<time>`. To undo a change, run
  `awstool restore` with that file.
- If the config changes while the tool is working, nothing is written.
- Access keys are never shown on screen. `delete` refuses profiles that have keys in the `credentials` file.
- `.gitignore` leaves out backups and AWS config files. Do not commit them.

The tool uses the standard AWS locations, and follows `AWS_CONFIG_FILE` and `AWS_SHARED_CREDENTIALS_FILE` if they
are set.

## License

[MIT](LICENSE)
