"""Plan tonight's deal alert and hand it to Firebase. Run by the scheduled GitHub job; needs deal_alert.py
beside it.

  send_deal_alert.py FEED.json --plan PLAN.json

What it does depends on the DEAL_ALERTS_MODE setting (anything else is refused, never treated as "live"):

  not set, or "dry-run"   Plans and prints what would be sent. No network, no key.
  "check"                 Also asks Firebase to check every message with its "validate only" switch: the key
                          and the messages are tested end to end, and nothing is delivered to anyone.
                          When nothing is planned (outside the evening window, say) it still tests the key:
                          one sample alert, "validate only", addressed to a group name no phone ever joins.
  "live"                  Sends. Only inside the GitHub job.

DEAL_ALERTS_SEND_NOW=true, which the job sets only when the owner starts a run by hand and ticks "send now",
lets today's alert go out from 9:00 AM Eastern instead of 8:00 PM. Nothing else changes: it is still the one
alert of the day, so the evening run then sends nothing. A scheduled run with it set is refused.
DEAL_ALERTS_ANY_HOUR=true, only together with "send now" and only in a run started by hand, is the owner's own
delivery test: the hours are not checked, so it can reach every phone in the groups at night. Still one alert a
day, never on a Sunday.

"check" and "live" read the Firebase service-account key (the JSON file's text) from FIREBASE_SERVICE_ACCOUNT.
The key, the access token and the project name are never printed: this job's log is public.

Live, in this order, so that the same alert can never go out twice:
  1. Take the newest files from GitHub and plan from them.
  2. Have Firebase check the key and every message (validate only). Any problem: stop, nothing sent.
  3. Write tonight's alert into two places and push them: FEED.json's log (the app reads it) and this job's
     own list, alerts/sent-log.json. If that cannot be saved: stop, nothing sent.
     A later run the same evening sees it and sends nothing.
  4. Send, one request per reader group.
  5. If a group's send definitely failed, take its line back out of both and push again.
The job's own list is what protects against a second send: the publisher replaces FEED.json with every new
batch of deals and could lose the log in it, but never writes alerts/sent-log.json. Planning always counts
both, and a live run puts lines that went missing from FEED.json back.
A group whose send got no clear answer (a timeout, an unknown error) stays logged as sent and is not tried
again: a reader may miss an alert, but never gets the same one twice.
A group whose send definitely failed, and whose line was taken back, is tried again by the next run that
evening: "once a day" is counted group by group, so that run sends to that group only.

A missed evening is reported, not passed over in silence. A live run that finds no deal to send in the last
20 minutes of the sending hours (9:10 to 9:30 PM Eastern), on an evening when an alert was allowed and nobody
has had one today, prints a line starting "NO ALERT TONIGHT:" and ends as a failed run, so GitHub emails the
owner. The same when the sending hours run out while tonight's alert is still being saved. (Not on a Sunday,
with the feed switched off, at the 3-day limit, or for a "send now" run; never in dry-run or check mode.)

Who can receive a message is fixed by deal_alert.py (one "condition" per reader group, this month's and last
month's names). Each message has an iPhone part and an Android part, which must say the same thing (same
wording keys and words, same collapse id, the Android time limit ending no later than the iPhone one). Before
anything goes out, every message is checked against all that again here, and a plan that names a single device,
a plain topic, or has any part missing, changed or added to, is refused whole.
"""
import argparse
import base64
import datetime as dt
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import deal_alert  # noqa: E402

MODES = ('dry-run', 'check', 'live')
SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
TOKEN_URL = 'https://oauth2.googleapis.com/token'
SEND_URL = 'https://fcm.googleapis.com/v1/projects/%s/messages:send'
TIMEOUT = 20
# Answers that mean Firebase certainly did not take the message. Anything else that is not a plain "200" is
# treated as "may have gone out": never tried again, and it stays logged as sent.
RETRY_STATUS = (429, 503)          # "too many right now" / "busy": tried again
RETRY_WAITS = (2, 6)               # seconds before the second and third try
REFUSED_STATUS = (400, 401, 403, 404)
STOP_STATUS = (401, 403, 404)      # the key or the project is wrong: no point trying the other groups
SAVE_TRIES = 5
GIT_TIMEOUT = 45
LEDGER = Path('alerts')/'sent-log.json'   # the job's own list of what it sent, beside the scripts
LOUD_LAST = dt.timedelta(minutes=20)      # the end of the sending hours in which a missed evening is reported
BOT = ['-c', 'user.name=github-actions[bot]', '-c', 'user.email=41898282+github-actions[bot]@users.noreply.github.com']


class NoAnswer(Exception):
    """The request may or may not have reached Firebase."""


def utc_now():
    return dt.datetime.now(dt.timezone.utc)


def http_post(url, headers, body):
    """(status, text). Raises NoAnswer when no usable reply came back."""
    request = urllib.request.Request(url, data=body, headers=headers, method='POST')
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as reply:
            return reply.status, reply.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode('utf-8', 'replace')
        except (OSError, http.client.HTTPException):
            return e.code, ''
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        raise NoAnswer(type(e).__name__)


def b64(raw):
    return base64.urlsafe_b64encode(raw).rstrip(b'=')


def load_key(text):
    """The parts of the service-account key this needs. Raises SystemExit with a reason that names no value."""
    if not text or not text.strip():
        raise SystemExit('No Firebase key: the FIREBASE_SERVICE_ACCOUNT secret is not set. Nothing was sent.')
    try:
        key = json.loads(text)
        if not isinstance(key, dict):
            raise ValueError
    except ValueError:
        raise SystemExit('The Firebase key is not the JSON key file\'s text. Nothing was sent.')
    need = ('project_id', 'client_email', 'private_key')
    if key.get('type') != 'service_account' or not all(isinstance(key.get(k), str) and key[k] for k in need):
        raise SystemExit('The Firebase key is not a service-account key file. Nothing was sent.')
    if not re.fullmatch(r'[a-z][a-z0-9-]{4,40}', key['project_id']):
        raise SystemExit('The Firebase key names a project in an unexpected form. Nothing was sent.')
    if 'PRIVATE KEY-----' not in key['private_key']:
        raise SystemExit('The Firebase key has no private key in it. Nothing was sent.')
    return key


def sign(private_key, data):
    """RSA-SHA256 with the openssl program. The key sits in a private temp folder only while it signs."""
    if not shutil.which('openssl'):
        raise SystemExit('The openssl program is missing on this machine. Nothing was sent.')
    folder = tempfile.mkdtemp(prefix='deal-alert-')
    try:
        path = os.path.join(folder, 'key.pem')
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(private_key)
        done = subprocess.run(['openssl', 'dgst', '-sha256', '-sign', path], input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
    except (OSError, subprocess.SubprocessError):
        raise SystemExit('Could not sign with the Firebase key. Nothing was sent.')
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    if done.returncode != 0 or not done.stdout:
        raise SystemExit('The Firebase key\'s private key could not be used to sign. Nothing was sent.')
    return done.stdout


def assertion(key, now):
    """The signed request for an access token (a JWT), good for ten minutes."""
    at = int(now.timestamp())
    head = b64(json.dumps({'alg': 'RS256', 'typ': 'JWT'}, separators=(',', ':')).encode())
    claims = b64(json.dumps({'iss': key['client_email'], 'scope': SCOPE, 'aud': TOKEN_URL, 'iat': at, 'exp': at + 600},
                            separators=(',', ':')).encode())
    signed = head + b'.' + claims
    return (signed + b'.' + b64(sign(key['private_key'], signed))).decode()


def access_token(key, now, post):
    form = ('grant_type=urn%3Aietf%3Aparams%3Aoauth%3Agrant-type%3Ajwt-bearer&assertion=' + assertion(key, now)).encode()
    try:
        status, text = post(TOKEN_URL, {'Content-Type': 'application/x-www-form-urlencoded'}, form)
    except NoAnswer as e:
        raise SystemExit('Google\'s sign-in did not answer (%s). Nothing was sent.' % e)
    try:
        reply = json.loads(text)
        token = reply.get('access_token') if isinstance(reply, dict) else None
    except ValueError:
        reply, token = None, None
    if status != 200 or not isinstance(token, str) or not token:
        why = reply.get('error') if isinstance(reply, dict) and isinstance(reply.get('error'), str) else ''
        why = why if re.fullmatch(r'[a-z_]{1,40}', why) else 'no reason given'
        raise SystemExit('Google refused the Firebase key (HTTP %d, %s). Nothing was sent.' % (status, why))
    return token


class Refused(Exception):
    """The plan is not exactly what deal_alert.py makes for this moment."""


# The app joins only the groups in deal_alert.GROUPS, so nothing sent to this name could reach a phone
# even if Firebase ignored "validate only".
KEY_TEST_GROUP = 'deals-keytest'


def key_test(key_text, now, post, sleep):
    """"check" with nothing planned: have Firebase check the key and one sample alert. Returns the exit code.

    The sample is built by deal_alert.message, so its shape is exactly tonight's, iPhone and Android parts
    alike, and Firebase checks both; only the address differs.
    """
    if KEY_TEST_GROUP in deal_alert.GROUPS or not KEY_TEST_GROUP.startswith('deals-'):
        raise SystemExit('The key test\'s group name is a real group. Nothing was sent.')
    key = load_key(key_text)
    sample = {'id': 'key-test', 'title': 'Key test', 'priceCents': 2000, 'referenceCents': 4000, 'referenceBasis': 'list',
              'expiresAt': deal_alert.iso(now + deal_alert.PUSH_LIFE + deal_alert.EXPIRY_MARGIN)}
    body, _ = deal_alert.message(deal_alert.ALL, sample, now)
    names = [KEY_TEST_GROUP + '-' + c for c in deal_alert.cohorts(now)]
    body['message']['condition'] = ' || '.join("'%s' in topics" % n for n in names)
    done = send({'alerts': [{'group': 'key test', 'message': body}]}, key, access_token(key, now, post), False, post, sleep)
    passed = done['sent'] == ['key test'] and not done['noAnswer'] and not done['failed']
    print('Key test (nothing delivered; addressed to a group no phone is in): %s.' % ('passed' if passed else 'DID NOT PASS'))
    return 0 if passed else 1


def verify(result, now):
    """Raise Refused unless the plan is exactly what deal_alert.py makes, and still in time at `now`."""
    def refuse(why):
        raise Refused(why)

    alerts = result.get('alerts')
    if not isinstance(alerts, list) or not 1 <= len(alerts) <= len(deal_alert.GROUPS):
        refuse('it has no alerts or too many')
    if result.get('clock') != 'real':
        refuse('it was made with a test time')
    try:
        made, send_by = deal_alert.instant(result['plannedAt']), deal_alert.instant(result['sendBy'])
    except (KeyError, ValueError):
        refuse('it does not say when it was made or by when it must be sent')
    if not made - deal_alert.CLOCK_ALLOWANCE <= now <= send_by:
        refuse('its sending time is over (or it is dated ahead)')
    seen = set()
    for a in alerts:
        group, deal = (a.get('group'), a.get('dealId')) if isinstance(a, dict) else (None, None)
        if group not in deal_alert.GROUPS or group in seen:
            refuse('an unknown group, or a group twice')
        seen.add(group)
        if not isinstance(deal, str) or not deal_alert.DEAL_ID.fullmatch(deal):
            refuse('a bad deal id')
        body = a.get('message')
        if not isinstance(body, dict) or set(body) != {'message'} or not isinstance(body['message'], dict):
            refuse('a message of the wrong shape')
        m = body['message']
        if set(m) != {'condition', 'data', 'apns', 'android'}:
            refuse('a message that names something other than a reader group, or lacks its iPhone or Android part')
        if m['condition'] != deal_alert.condition(group, made) or m['condition'] != deal_alert.condition(group, now):
            refuse('a message that does not go to its own group\'s two months')
        if m['data'] != {'kind': 'deal', 'dealId': deal}:
            refuse('a message that is not a deal alert for its deal')
        try:
            alert = m['apns']['payload']['aps']['alert']
            expires = int(m['apns']['headers']['apns-expiration'])
        except (KeyError, TypeError, ValueError):
            refuse('a message without its text or its time limit')
        if not isinstance(alert, dict) or alert.get('title-loc-key') != 'DEAL_ALERT_TITLE' \
                or alert.get('loc-key') not in deal_alert.PREVIEW or not isinstance(alert.get('loc-args'), list) \
                or len(alert['loc-args']) != 3 or not all(isinstance(x, str) and x for x in alert['loc-args']):
            refuse('a message whose text is not the deal alert\'s')
        if not now.timestamp() < expires <= (now + deal_alert.PUSH_LIFE + deal_alert.CLOCK_ALLOWANCE).timestamp():
            refuse('a message whose time limit is wrong')
        # The Android part: exactly these fields, saying exactly what the iPhone part says.
        try:
            collapse = m['apns']['headers']['apns-collapse-id']
            android = m['android']
            note = android['notification']
        except (KeyError, TypeError, IndexError):
            refuse('a message without its Android part')
        if type(android) is not dict or set(android) != {'priority', 'ttl', 'collapse_key', 'notification'} or type(note) is not dict \
                or set(note) != {'title_loc_key', 'body_loc_key', 'body_loc_args', 'channel_id', 'tag'}:
            refuse('a message whose Android part has a field missing or one too many')
        if android['priority'] != 'HIGH' or note['channel_id'] != 'deal_alerts' or note['title_loc_key'] != 'deal_alert_title':
            refuse('a message whose Android part is not a deal alert')
        day = 'deal-' + made.astimezone(deal_alert.EASTERN).strftime('%Y%m%d')
        if collapse != day or android['collapse_key'] != day or note['tag'] != day:
            refuse('a message whose Android part is not the alert of its day')
        if note['body_loc_key'] not in ('deal_alert_body_percent', 'deal_alert_body_list') or note['body_loc_key'] != alert['loc-key'].lower() \
                or type(note['body_loc_args']) is not list or note['body_loc_args'] != alert['loc-args']:
            refuse('a message whose Android text is not its iPhone text')
        ttl = android['ttl']
        if not isinstance(ttl, str) or not re.fullmatch(r'[1-9][0-9]{0,5}s', ttl):
            refuse('a message whose Android time limit is wrong')
        ttl = int(ttl[:-1])
        # Whole seconds from the planning time to the iPhone part's limit, never past it, and never longer
        # than the planner's own limit.
        if ttl != (dt.datetime.fromtimestamp(expires, dt.timezone.utc) - made) // dt.timedelta(seconds=1) \
                or made + dt.timedelta(seconds=ttl) > dt.datetime.fromtimestamp(expires, dt.timezone.utc) \
                or dt.timedelta(seconds=ttl) > deal_alert.PUSH_LIFE:
            refuse('a message whose Android time limit is wrong')


def reason(text):
    """Firebase's own short error word ("INVALID_ARGUMENT"), never its full text: that can name the project."""
    try:
        status = json.loads(text)['error']['status']
        return status if isinstance(status, str) and re.fullmatch(r'[A-Z_]{1,40}', status) else 'error'
    except (ValueError, KeyError, TypeError):
        return 'error'


def send(result, key, token, live, post, sleep):
    """One request per group. Returns {'sent': [...], 'noAnswer': [...], 'failed': {group: why}}.

    Not live: Firebase only checks each message ("validate only") and delivers nothing.
    """
    url = SEND_URL % key['project_id']
    headers = {'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json; charset=UTF-8'}
    out = {'sent': [], 'noAnswer': [], 'failed': {}}
    stopped = None
    for a in result['alerts']:
        group = a['group']
        if stopped:
            out['failed'][group] = 'not tried (%s)' % stopped
            continue
        body = {'message': a['message']['message']}
        if not live:
            body['validate_only'] = True
        data = json.dumps(body, ensure_ascii=False, separators=(',', ':')).encode()
        for attempt in range(len(RETRY_WAITS) + 1):
            try:
                status, text = post(url, headers, data)
                if status != 200 and status not in RETRY_STATUS and status not in REFUSED_STATUS:
                    raise NoAnswer('HTTP %d' % status)
            except NoAnswer as e:
                # Unknown whether it went out: not tried again, and (live) it stays in the log as sent.
                out['noAnswer'].append(group)
                print('%-13s no clear answer (%s); not tried again' % (group, e))
                break
            except Exception as e:   # anything unforeseen is treated the same way: never a second send
                out['noAnswer'].append(group)
                print('%-13s no clear answer (%s); not tried again' % (group, type(e).__name__))
                break
            if status == 200:
                out['sent'].append(group)
                print('%-13s %s' % (group, 'sent' if live else 'passed Firebase\'s check (not delivered)'))
                break
            why = 'HTTP %d %s' % (status, reason(text))
            if status in RETRY_STATUS and attempt < len(RETRY_WAITS):
                print('%-13s %s; trying again' % (group, why))
                sleep(RETRY_WAITS[attempt])
                continue
            out['failed'][group] = why
            print('%-13s %s: %s' % (group, 'FAILED' if live else 'did not pass', why))
            if status in STOP_STATUS:
                stopped = 'Firebase refused the key or the project: ' + why
            break
    return out


def read_ledger(repo, now):
    """The job's own list of sent alerts (usable lines only). A missing or unreadable file is an empty list."""
    try:
        raw = json.loads((repo/LEDGER).read_bytes())
    except (OSError, ValueError):
        return []
    return deal_alert.clean_alerts(raw.get('alerts') if isinstance(raw, dict) else None, now)[0]


def write_ledger(repo, lines, now):
    lines = deal_alert.clean_alerts(lines, now)[0]
    text = '{"alerts": [\n' + ',\n'.join(json.dumps(e, ensure_ascii=False, separators=(',', ':')) for e in lines) + '\n]}\n'
    (repo/LEDGER).parent.mkdir(exist_ok=True)
    deal_alert.write_atomic(repo/LEDGER, text.encode())


def plan_lines(result):
    at = deal_alert.iso(deal_alert.instant(result['plannedAt']))
    return [{'at': at, 'group': a['group'], 'dealId': a['dealId']} for a in result['alerts']]


def make_plan(feed_path, plan_path, now, mode, send_now=False, any_hour=False):
    feed = deal_alert.load_feed(feed_path)
    # Both logs count: the one in the feed file and the job's own.
    own = read_ledger(feed_path.resolve().parent, now)
    feed = dict(feed, alerts=(feed['alerts'] if isinstance(feed.get('alerts'), list) else []) + own)
    result = deal_alert.plan(feed, now, send_now, any_hour)
    result['clock'] = 'real'
    deal_alert.write_atomic(plan_path, json.dumps(result, indent=2, ensure_ascii=False).encode() + b'\n')
    print('Mode: %s. Planned at %s (%s).' % (mode, result['plannedAt'], result['sendWindow']['eastern']))
    for line in result['skipped']:
        print('  note: ' + line)
    for a in result['alerts']:
        print('  %-13s %-28s %s' % (a['group'], a['dealId'], a['preview']))
    if not result['alerts']:
        print('Nothing to send.')
    return result


def missed(result, now, had_plan=False, send_now=False):
    """What to say when this run must be reported as a missed evening, or None when it need not be.

    `result` is a plan with nothing in it, made at `now`. `had_plan`: earlier in this same run there was an
    alert to send, which could not be saved. Decided from the planner's own word for why nothing is planned
    (`nothing`), never from its wording. Only these two cases are a missed evening:
      - no deal to send ("no-deal": an alert was allowed tonight and nobody has had one today) with at most
        LOUD_LAST of the ordinary sending hours left. Earlier in the evening a later run may still find one;
      - the sending hours ended ("outside") while this run was still trying to save tonight's alert.
    A "send now" run is the owner's own and is never reported.
    """
    if send_now is True or result.get('alerts'):
        return None
    why = result.get('nothing')
    notes = [n for n in result.get('skipped') or [] if isinstance(n, str)]
    east = now.astimezone(deal_alert.EASTERN)
    end = dt.datetime.combine(east.date(), deal_alert.WINDOW_END, tzinfo=deal_alert.EASTERN)
    if why == 'no-deal' and end - LOUD_LAST <= east <= end:
        return '%s The sending hours end at 9:30 PM Eastern.' % (notes[-1] if notes else 'There is no deal to send.')
    if why == 'outside' and had_plan is True:
        return 'The sending hours ended while tonight\'s alert was being saved. It was not sent.'
    return None


# --- the copy of the repository this runs in (live only) ---

def git(repo, *args):
    """True when the git command worked. On failure, one short line of what git said."""
    try:
        done = subprocess.run(['git', *BOT, *args], cwd=str(repo), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=GIT_TIMEOUT, text=True, errors='replace')
    except (OSError, subprocess.SubprocessError) as e:
        print('  git %s: %s' % (args[0], type(e).__name__))
        return False
    if done.returncode != 0:
        print('  git %s: %s' % (args[0], (done.stdout.strip().splitlines() or ['failed'])[-1][:160]))
    return done.returncode == 0


def newest(repo):
    """Make this copy exactly what is on GitHub now (a new batch of deals may have been published)."""
    return git(repo, 'fetch', '--quiet', 'origin', 'main') and git(repo, 'reset', '--quiet', '--hard', 'FETCH_HEAD')


def push(repo, name, note):
    """Commit the deals file and the job's own list, and push."""
    names = [n for n in (name, str(LEDGER)) if (repo/n).is_file()]
    return git(repo, 'add', '--', *names) and git(repo, 'commit', '--quiet', '-m', note) \
        and git(repo, 'push', '--quiet', 'origin', 'HEAD:refs/heads/main')


def logged(repo, result, now):
    """Whether every alert of this plan is in the job's own list."""
    have = {(e['at'], e['group'], e['dealId']) for e in read_ledger(repo, now)}
    return all((e['at'], e['group'], e['dealId']) in have for e in plan_lines(result))


def take_back(repo, feed_path, plan_path, result, groups, clock, sleep):
    """Remove the log lines of groups that were not sent. True when GitHub's copy no longer has them."""
    for attempt in range(1, SAVE_TRIES + 1):
        if attempt > 1:
            sleep(5 * (attempt - 1))
        if not newest(repo):
            continue
        now = clock()
        try:
            removed = deal_alert.unrecord(feed_path, plan_path, groups, now)
            gone = {(e['at'], e['group'], e['dealId']) for e in plan_lines(result) if e['group'] in groups}
            own = read_ledger(repo, now)
            kept = [e for e in own if (e['at'], e['group'], e['dealId']) not in gone]
            if len(kept) != len(own):
                write_ledger(repo, kept, now)
        except (SystemExit, OSError) as e:
            print('  ' + (str(e) if isinstance(e, SystemExit) else type(e).__name__))
            return False
        if not removed and len(kept) == len(own):
            return True
        if push(repo, feed_path.name, 'Take back unsent deal alert'):
            return True
    return False


def settle_wait(feed_path, now):
    """Seconds to wait until the deals file is old enough to have reached phones (a few to spare): 5 to 400."""
    try:
        made = deal_alert.instant(deal_alert.load_feed(feed_path).get('generatedAt'))
        left = (made + deal_alert.SETTLE - now).total_seconds() + 5
    except (SystemExit, ValueError):
        left = 0
    return int(min(max(left, 5), 400))


def live(feed_path, plan_path, key, clock, post, sleep, send_now=False, any_hour=False):
    repo = feed_path.resolve().parent
    token = None
    result = None
    settled = False         # this run already waited once for a just-published deals file
    had_plan = False        # this run had an alert to send (and, if it is planning again, could not save it)
    for attempt in range(1, SAVE_TRIES + 1):
        if attempt > 1:
            sleep(5 * (attempt - 1))
        if not newest(repo):
            print('Could not get the newest deals file from GitHub (try %d of %d).' % (attempt, SAVE_TRIES))
            continue
        now = clock()
        if result is not None and result['alerts'] and logged(repo, result, now):
            # The last push did arrive, it only looked as if it had not.
            break
        # Lines the job sent that a newly published deals file no longer has are put back.
        try:
            restored = deal_alert.restore(feed_path, read_ledger(repo, now), now)
        except SystemExit as e:
            raise SystemExit('The alert log could not be written: %s Nothing was sent.' % e)
        if restored:
            print('Put %d line(s) back into the deals file\'s alert log.' % restored)
        result = make_plan(feed_path, plan_path, now, 'live', send_now, any_hour)
        if not result['alerts']:
            if restored and not push(repo, feed_path.name, 'Restore deal alert log'):
                print('Could not save the alert log to GitHub (try %d of %d).' % (attempt, SAVE_TRIES))
                continue
            if result.get('nothing') == 'just-published' and not settled:
                # The deals file is minutes old (its publication may be what started this run). Wait, once,
                # until phones can see it, then plan again: a later run might start late or not at all.
                settled = True
                wait = settle_wait(feed_path, now)
                print('The deals file was just published: waiting %d seconds, then planning again.' % wait)
                sleep(wait)
                continue
            why = missed(result, now, had_plan, send_now)
            if why:
                # A failed run: GitHub tells the owner. Nothing was sent and nothing was logged.
                print('NO ALERT TONIGHT: ' + why)
                return 1
            return 0
        had_plan = True
        try:
            verify(result, now)
        except Refused as e:
            raise SystemExit('The plan was refused: %s. Nothing was sent.' % e)
        if token is None:
            token = access_token(key, now, post)
        checked = send(result, key, token, False, post, sleep)
        if checked['failed'] or checked['noAnswer']:
            raise SystemExit('Firebase did not pass every message. Nothing was sent and nothing was logged.')
        try:
            deal_alert.record(feed_path, plan_path, None, clock(), False)
            write_ledger(repo, read_ledger(repo, now) + plan_lines(result), now)
        except (SystemExit, OSError) as e:
            raise SystemExit('The alert log could not be written: %s Nothing was sent.'
                             % (e if isinstance(e, SystemExit) else type(e).__name__))
        if push(repo, feed_path.name, 'Record deal alert'):
            break
        print('Could not save the alert log to GitHub (try %d of %d).' % (attempt, SAVE_TRIES))
    else:
        raise SystemExit('The alert log could not be saved to GitHub, so nothing was sent.')

    # From here the file on GitHub says tonight's alert went out: no later run will send it again.
    print('Alert log saved. Sending.')
    try:
        verify(result, clock())
        done = send(result, key, token, True, post, sleep)
    except Refused as e:
        print('Not sent: %s.' % e)
        done = {'sent': [], 'noAnswer': [], 'failed': {a['group']: 'not sent' for a in result['alerts']}}
    print('Sent: %d ok, %d without a clear answer, %d failed.' % (len(done['sent']), len(done['noAnswer']), len(done['failed'])))
    if done['noAnswer']:
        # Reported as a failed run so the owner hears about it; these stay logged as sent on purpose.
        print('May not have arrived (kept in the log as sent, not tried again): ' + ', '.join(done['noAnswer']))
    if not done['failed']:
        return 1 if done['noAnswer'] else 0
    failed = [g for g in deal_alert.GROUPS if g in done['failed']]
    if take_back(repo, feed_path, plan_path, result, failed, clock, sleep):
        print('Taken back out of the log (not sent): ' + ', '.join(failed))
    else:
        print('Not sent, but still in the log (could not be taken back): ' + ', '.join(failed))
    return 1


def run(feed_path, plan_path, mode, key_text, clock=utc_now, post=http_post, sleep=time.sleep, in_job=None, send_now=False,
        any_hour=False):
    """Returns the process exit code. `clock`, `post`, `sleep` and `in_job` are replaced in tests."""
    send_now = send_now is True
    if any_hour is not False and not (any_hour is True and send_now):
        raise SystemExit('"Any hour" only works together with "send now". Nothing was sent.')
    feed_path, plan_path = Path(feed_path), Path(plan_path)
    if mode not in MODES:
        raise SystemExit('DEAL_ALERTS_MODE must be dry-run, check or live (got something else). Nothing was sent.')
    if mode == 'live':
        if in_job is None:
            in_job = os.environ.get('GITHUB_ACTIONS') == 'true'
        if not in_job:
            # It rewrites the working copy to match GitHub; a folder with someone's work in it must never be used.
            raise SystemExit('"live" only runs inside the GitHub job. Nothing was sent.')
        if plan_path.resolve().parent == feed_path.resolve().parent or feed_path.resolve().parent in plan_path.resolve().parents:
            raise SystemExit('The plan file must be outside the repository folder. Nothing was sent.')
        return live(feed_path, plan_path, load_key(key_text), clock, post, sleep, send_now, any_hour)
    now = clock()
    result = make_plan(feed_path, plan_path, now, mode, send_now, any_hour)
    if not result['alerts']:
        return key_test(key_text, now, post, sleep) if mode == 'check' else 0
    if mode == 'dry-run':
        print('Dry run: nothing was sent and Firebase was not contacted.')
        return 0
    key = load_key(key_text)
    try:
        verify(result, now)
    except Refused as e:
        raise SystemExit('The plan was refused: %s. Nothing was sent.' % e)
    done = send(result, key, access_token(key, now, post), False, post, sleep)
    print('Checked (nothing delivered): %d passed, %d without a clear answer, %d did not pass.'
          % (len(done['sent']), len(done['noAnswer']), len(done['failed'])))
    return 1 if done['failed'] or done['noAnswer'] else 0


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('feed', type=Path, help='verified-deals.json')
    ap.add_argument('--plan', type=Path, required=True, metavar='PLAN.json', help='where to write tonight\'s plan')
    a = ap.parse_args()
    mode = (os.environ.get('DEAL_ALERTS_MODE') or '').strip().lower() or 'dry-run'
    send_now = (os.environ.get('DEAL_ALERTS_SEND_NOW') or '').strip().lower() == 'true'
    if send_now and os.environ.get('GITHUB_EVENT_NAME') == 'schedule':
        raise SystemExit('"Send now" is only for a run the owner starts by hand. Nothing was sent.')
    any_hour = (os.environ.get('DEAL_ALERTS_ANY_HOUR') or '').strip().lower() == 'true'
    if any_hour and os.environ.get('GITHUB_EVENT_NAME') != 'workflow_dispatch':
        raise SystemExit('"Any hour" is only for a run the owner starts by hand. Nothing was sent.')
    sys.exit(run(a.feed, a.plan, mode, os.environ.get('FIREBASE_SERVICE_ACCOUNT'), send_now=send_now, any_hour=any_hour))


if __name__ == '__main__':
    main()
