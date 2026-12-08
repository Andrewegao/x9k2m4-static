"""Plan the evening deal alert from the app's feed file, and keep the feed's alert log.

This script only reads and writes local files and prints. Nothing in it can send a notification or reach the
network: sending the planned messages is a separate step the owner does by other means.

  deal_alert.py FEED.json [--out PLAN.json]     plan tonight's alert. Writes PLAN.json (default:
                                                deal-alert-plan-latest.json beside this script) with one
                                                ready-to-send Firebase message per reader group
                                                (one message for iPhones and Android phones alike).
  deal_alert.py FEED.json --record PLAN.json    after that plan was sent: add its alerts to the "alerts" list
                                                inside FEED.json, dated when the plan was made. Only that list
                                                changes. The app reads it once FEED.json is committed and pushed
                                                (a separate, deliberate step). If only some groups went out,
                                                add --groups deals-all,deals-home (the ones that were sent).
                                                A plan must be sent by its "sendBy" time and is recorded once.

FEED.json is the local, up-to-date copy of verified-deals.json. --now and --sent-at (times like
2026-12-08T01:30:00Z) exist for testing and for recording a send after the fact.

When an alert may go out (all decided in US Eastern time):
  - only between 8:00 and 9:30 PM, never on a Sunday (the weekly settlements digest is that evening);
    a run the owner starts by hand with "send now" may go out from 9:00 AM instead (same day rules);
  - at most once a day to any one group, and on at most 3 of any 7 days in a row. "Once a day" is counted per
    group: if a group's send failed and was taken back out of the log, a later run the same evening may still
    send to that group, and only to it;
  - never the same deal twice to the same group;
  - not in the first 6 minutes after the deals file was made: phones read it through a cache that can still
    hand out the file before it, and a tapped alert must find its deal. The next run sends. (Not applied in the
    last 12 minutes of the sending hours, or to a "send now" run.)
Which deal: only one every US reader can buy as shown: in the feed, switched on, item plus shipping within
$200, at least $10 and 20% under its reference price, with a photo, and still valid for 2 more hours. The
feed's own quality score (the curated order) ranks them, then the bigger percent off.
Who gets what: each category group gets its category's best deal, or the overall best when its category has
none; "deals-all" gets the overall best; "deals-weekly" gets the overall best at most once in 7 days.

Readers join a group whose name ends in the month they last opened the app ("deals-home-2612"). Each message
goes to this month's and last month's name only, so alerts stop by themselves for anyone away for a month or
two, and resume when they come back.
"""
import argparse
import datetime as dt
import json
import os
import re
import tempfile
import unicodedata
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
CATEGORIES = ['Tech', 'Home', 'Style', 'Beauty', 'Sports', 'Gaming', 'Kids', 'Health', 'Books', 'Pets']   # the app's list (VerifiedDeal.categories)
ALL, WEEKLY = 'deals-all', 'deals-weekly'
GROUPS = [ALL, WEEKLY] + ['deals-' + c.lower() for c in CATEGORIES]
EASTERN = ZoneInfo('America/New_York')
WINDOW_START, WINDOW_END = dt.time(20, 0), dt.time(21, 30)
EARLY_START = dt.time(9, 0)   # a "send now" run: any time of day from here to WINDOW_END, never at night
#                               (unless the owner also asks for "any hour", their own delivery test)
LOG_DAYS = 14
LOG_LIMIT = 400
MAX_ALERT_DAYS = 3            # in any 7 days in a row
BUDGET_CENTS = 20_000         # the app hides anything above this
MIN_SAVING_CENTS = 1_000
MIN_PERCENT = 20
MIN_LIFE = dt.timedelta(hours=2)
PUSH_LIFE = dt.timedelta(hours=3)
EXPIRY_MARGIN = dt.timedelta(minutes=30)
CLOCK_ALLOWANCE = dt.timedelta(minutes=5)
SETTLE = dt.timedelta(minutes=6)          # a deals file younger than this may not have reached every phone yet
SETTLE_UNTIL = dt.timedelta(minutes=12)   # ...unless the sending hours end within this: then it goes out anyway
# plan()'s "nothing" word: why nothing is planned, for the sender (which reports a missed evening).
NOTHING = ('sunday', 'outside', 'switched-off', 'sent-today', 'limit', 'just-published', 'no-deal')
IMAGE_HOSTS = {'cdn.shopify.com', 'm.media-amazon.com'}   # the hosts the app will draw a photo from
PRODUCT_LINK = re.compile(r'/dp/[A-Z0-9]{10}/?')          # what the app accepts for www.amazon.com
TEXT_LIMITS = (('title', 80), ('merchant', 40), ('variant', 100))
MAX_CENTS = 1_000_000
DEAL_ID = re.compile(r'[a-zA-Z0-9_-]{1,100}')
TOPIC = re.compile(r'[a-zA-Z0-9\-_.~%]+')                 # Firebase's rule for a group name
# For the owner's eyes only. The words a reader sees come from the apps' own translations of these keys: the
# iPhone app's under these names, the Android app's string resources under the lowercase names (ANDROID_KEYS).
PREVIEW = {'DEAL_ALERT_BODY_PERCENT': '{0} is {1}, {2} off.', 'DEAL_ALERT_BODY_LIST': '{0} is {1}, {2} off the list price.'}
TITLE_KEY = 'DEAL_ALERT_TITLE'
ANDROID_KEYS = {k: k.lower() for k in [TITLE_KEY] + list(PREVIEW)}   # iPhone key -> Android string resource name
ANDROID_CHANNEL = 'deal_alerts'          # the notification channel the Android app creates for deal alerts


def iso(t):
    return t.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.') + f'{t.microsecond//1000:03d}Z'


def instant(s):
    if not isinstance(s, str) or not re.fullmatch(r'\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d{3})?Z', s):
        raise ValueError('bad time')
    return dt.datetime.fromisoformat(s.replace('Z', '+00:00'))


def whole(v):
    return isinstance(v, int) and not isinstance(v, bool)


def eastern_day(t):
    return t.astimezone(EASTERN).date()


def clean_alerts(raw, now):
    """The usable part of a feed file's "alerts" list: (entries oldest first, too old, malformed).

    An entry needs a readable time, a known group and a plain deal id. Entries older than LOG_DAYS, or dated
    ahead of now, are left out. Never raises: a bad log is dropped, not an error.
    """
    if raw is None:
        return [], 0, 0
    if not isinstance(raw, list):
        return [], 0, 1
    kept, old, bad, seen = [], 0, 0, set()
    for e in raw:
        try:
            if not isinstance(e, dict):
                raise ValueError
            at = instant(e.get('at'))
            group, deal = e.get('group'), e.get('dealId')
            if not isinstance(group, str) or group not in GROUPS or not isinstance(deal, str) or not DEAL_ID.fullmatch(deal):
                raise ValueError
            if at > now + CLOCK_ALLOWANCE:
                raise ValueError
        except (ValueError, OverflowError):
            bad += 1
            continue
        if now - at > dt.timedelta(days=LOG_DAYS):
            old += 1
            continue
        key = (iso(at), group, deal)
        if key in seen:
            continue
        seen.add(key)
        kept.append({'at': iso(at), 'group': group, 'dealId': deal})
    kept.sort(key=lambda e: (e['at'], GROUPS.index(e['group'])))
    if len(kept) > LOG_LIMIT:
        old += len(kept) - LOG_LIMIT
        kept = kept[-LOG_LIMIT:]
    return kept, old, bad


def write_atomic(path, data):
    """Replace a file in one step: a reader (or a crash) sees the whole old file or the whole new one."""
    path = Path(os.path.realpath(path))   # a link stays a link; the file it points to is replaced
    try:
        mode = path.stat().st_mode & 0o777
    except FileNotFoundError:
        mode = 0o644
    fd, temp = tempfile.mkstemp(dir=str(path.parent), prefix='.' + path.name + '.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(temp, mode)
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def cohorts(now):
    """This month's and last month's suffix, in UTC: the two months of readers an alert goes to."""
    t = now.astimezone(dt.timezone.utc)
    y, m = t.year, t.month
    py, pm = (y, m - 1) if m > 1 else (y - 1, 12)
    return ['%02d%02d' % (y % 100, m), '%02d%02d' % (py % 100, pm)]


def condition(group, now):
    if group not in GROUPS:
        raise ValueError('unknown group ' + repr(group))
    names = [group + '-' + c for c in cohorts(now)]
    if len(set(names)) != 2 or not all(TOPIC.fullmatch(n) for n in names):
        raise ValueError('bad group name for ' + group)
    text = ' || '.join("'%s' in topics" % n for n in names)
    if text.count(' in topics') != 2:
        raise ValueError('bad condition for ' + group)
    return text


def percent_off(offer):
    """The whole percent the app's card shows for this offer ("−20%"), so an alert never says more or less.

    Same arithmetic as the card (DealTile.percent): whole cents, integer division, rounded down, so a true 20%
    is 20 (price 8000 against 10000), never 19 from floating point. 0 when there is no saving, as on the card.
    `saves_enough` is the 20% rule itself; it agrees with this (a deal passes it exactly when this is >= 20).
    """
    price, ref = offer['priceCents'], offer['referenceCents']
    if ref <= 0 or ref <= price:
        return 0
    return (ref - price) * 100 // ref


def saves_enough(offer):
    """At least MIN_PERCENT under the reference price, in exact whole-cent arithmetic."""
    return (offer['referenceCents'] - offer['priceCents']) * 100 >= MIN_PERCENT * offer['referenceCents']


def unfit(offer, now):
    """Why an offer cannot be alerted, or None when it can."""
    if not isinstance(offer, dict):
        return 'not an offer'
    if not isinstance(offer.get('id'), str) or not DEAL_ID.fullmatch(offer['id']):
        return 'bad id'
    if not all(whole(offer.get(k)) for k in ('priceCents', 'shippingCents', 'referenceCents', 'quality')):
        return 'missing price, shipping, reference or quality'
    price, shipping, ref = offer['priceCents'], offer['shippingCents'], offer['referenceCents']
    if price <= 0 or shipping < 0 or ref <= price:
        return 'no saving'
    # From here to the photo: the app's own rules (VerifiedDeal.isValid). A deal the app would drop, or show
    # without its photo, must never be alerted.
    if max(price, shipping, ref) > MAX_CENTS or not 0 <= offer['quality'] <= 100:
        return 'a price or the quality score is out of the range the app accepts'
    for key, limit in TEXT_LIMITS:
        text = offer.get(key)
        if not isinstance(text, str) or not text or len(text) > limit or '<' in text or '>' in text \
                or any(unicodedata.category(c) in ('Cc', 'Cf') for c in text):
            return 'title, merchant or variant the app would reject'
    link = offer.get('merchantURL')
    try:
        parts = urlsplit(link) if isinstance(link, str) and len(link) <= 1500 else None
    except ValueError:
        parts = None
    # Only Amazon product links for now: it is all the publisher puts in the feed.
    if not parts or parts.scheme != 'https' or parts.netloc != 'www.amazon.com' or not PRODUCT_LINK.fullmatch(parts.path) \
            or parts.query or '?' in link or '#' in link:
        return 'product link the app would reject (only Amazon product pages are alerted)'
    if offer.get('category') not in CATEGORIES or offer.get('availability') != 'in_stock':
        return 'unknown category or not in stock'
    if offer.get('currency') != 'USD' or offer.get('market') != 'US':
        return 'not a US dollar offer'
    # The alert goes to everyone in a group: only offers every US reader sees without setting anything.
    if offer.get('eligibility') != 'US-50-DC-street-standard':
        return 'not shown to every US reader'
    if offer.get('referenceBasis') not in ('previous', 'msrp', 'list'):
        return 'unknown reference price'
    if not offer['title'].strip():
        return 'blank title'
    try:
        checked, expires = instant(offer.get('checkedAt')), instant(offer.get('expiresAt'))
    except ValueError:
        return 'bad check or expiry time'
    if checked > now + CLOCK_ALLOWANCE or now - checked > dt.timedelta(hours=6) or expires - checked > dt.timedelta(hours=6):
        return 'check is too old (or dated ahead)'
    if expires - now < MIN_LIFE:
        return 'expires within 2 hours'
    if price + shipping > BUDGET_CENTS:
        return 'over $200 with shipping'
    if ref - price - shipping < MIN_SAVING_CENTS:
        return 'saves under $10'
    if not saves_enough(offer):
        return 'under 20% off'
    image = offer.get('imageURL')
    try:
        parts = urlsplit(image) if isinstance(image, str) and len(image) <= 1500 else None
    except ValueError:
        parts = None
    # The whole host part must be one of the photo hosts as written: no port, no user name, no capitals.
    if not parts or parts.scheme != 'https' or parts.netloc not in IMAGE_HOSTS or '#' in image:
        return 'no photo the app would show'
    return None


def short_name(title, limit=60):
    t = re.sub(r'\s+', ' ', title).strip()
    if len(t) <= limit:
        return t
    cut = t[:limit - 1].rsplit(' ', 1)[0].rstrip(' ,;:-|/&(')
    return cut + '…'


def money(cents):
    """"$39" for whole dollars, "$35.99" otherwise: the way the app's cards show a price."""
    return '$%d' % (cents // 100) if cents % 100 == 0 else '$%d.%02d' % (cents // 100, cents % 100)


def message(group, offer, now):
    """One complete Firebase (FCM HTTP v1) request body for one group: one message that reaches iPhones (its
    "apns" part) and Android phones (its "android" part) in the group alike.

    Both parts carry the same wording key and the same three words to fill in, the same "deal of the day"
    collapse id, and end at the same instant: Android's "ttl" counts whole seconds from the planning time
    (as written in the plan, to the millisecond) to the second the iPhone part's apns-expiration names, rounded
    down, so it never ends later.
    """
    key = 'DEAL_ALERT_BODY_PERCENT' if offer['referenceBasis'] == 'previous' else 'DEAL_ALERT_BODY_LIST'
    args = [short_name(offer['title']), money(offer['priceCents']), '%d%%' % percent_off(offer)]
    # Not delivered late: a phone that was off gets nothing once the deal is close to its end.
    until = min(now + PUSH_LIFE, instant(offer['expiresAt']) - EXPIRY_MARGIN)
    expires = int(until.timestamp())
    collapse = 'deal-' + now.astimezone(EASTERN).strftime('%Y%m%d')
    ttl = (dt.datetime.fromtimestamp(expires, dt.timezone.utc) - instant(iso(now))) // dt.timedelta(seconds=1)
    body = {'message': {
        'condition': condition(group, now),
        'data': {'kind': 'deal', 'dealId': offer['id']},
        'apns': {
            'headers': {'apns-push-type': 'alert', 'apns-priority': '10', 'apns-expiration': str(expires),
                        'apns-collapse-id': collapse},
            'payload': {'aps': {'alert': {'title-loc-key': TITLE_KEY, 'loc-key': key, 'loc-args': args},
                                'sound': 'default', 'thread-id': 'freeclaim-deals'}},
        },
        'android': {
            'priority': 'HIGH',
            'ttl': '%ds' % ttl,
            'collapse_key': collapse,
            'notification': {'title_loc_key': ANDROID_KEYS[TITLE_KEY], 'body_loc_key': ANDROID_KEYS[key], 'body_loc_args': list(args),
                             'channel_id': ANDROID_CHANNEL, 'tag': collapse},
        },
    }}
    return body, PREVIEW[key].format(*args)


def load_feed(path):
    try:
        feed = json.loads(Path(path).read_bytes())
    except (OSError, ValueError) as e:
        raise SystemExit('Cannot read the feed file %s: %s' % (path, e))
    if not isinstance(feed, dict) or feed.get('schemaVersion') != 1 or not isinstance(feed.get('offers'), list):
        raise SystemExit('%s is not the app feed file (verified-deals.json).' % path)
    return feed


def plan(feed, now, send_now=False, any_hour=False):
    """`send_now`: the owner asked for today's alert right away. Only the hours change (from 9:00 AM instead
    of 8:00 PM); once a day, the Sunday rule and every rule about the deal stay as they are.
    `any_hour`, only together with `send_now`: the owner's own test of delivery. The hours are not checked at
    all, so it can reach every phone in the groups at night; everything else stays as it is.

    The result's "nothing" is None when something is planned, else one word from NOTHING saying why not.
    "no-deal" means: an evening on which an alert was allowed, nobody has had one today, and there is no deal
    to send (the sender reports that as a missed evening when the sending hours are about to end)."""
    east = now.astimezone(EASTERN)
    today = east.date()
    early = send_now is True
    late = early and any_hour is True
    hours = "any hour, send now, owner's test" if late else '9:00 AM–9:30 PM Eastern, send now' if early else '8:00–9:30 PM Eastern'
    start = dt.datetime.combine(today, dt.time.min if late else EARLY_START if early else WINDOW_START, tzinfo=EASTERN)
    end = dt.datetime.combine(today, dt.time.max if late else WINDOW_END, tzinfo=EASTERN)
    out = {'plannedAt': iso(now),
           'sendWindow': {'eastern': today.strftime('%a %b ') + '%d, %s' % (today.day, hours), 'from': iso(start), 'until': iso(end)},
           'feedRevision': feed.get('revision'), 'alerts': [], 'skipped': [], 'nothing': None}

    def stop(why, word):
        out['skipped'].append(why)
        out['nothing'] = word
        return out

    log, old, bad = clean_alerts(feed.get('alerts'), now)
    if bad:
        out['skipped'].append('%d unreadable line(s) in the alert log were ignored' % bad)
    if east.weekday() == 6:
        return stop('No alert on a Sunday.', 'sunday')
    if not start <= east <= end:
        return stop('Outside %s (it is %s Eastern).' % (hours.split(',')[0], east.strftime('%I:%M %p').lstrip('0')), 'outside')
    if feed.get('enabled') is not True:
        return stop('The feed is switched off.', 'switched-off')
    days = {eastern_day(instant(e['at'])) for e in log}
    # Once a day, group by group: a group with a line dated today is done. A group without one (its send failed
    # and its line was taken back) may still get today's alert from a later run.
    done = {e['group'] for e in log if eastern_day(instant(e['at'])) == today}
    if all(g in done for g in GROUPS):
        return stop('An alert already went out today.', 'sent-today')
    # Today is not counted here: when some groups already have today's alert, today is one of the three days.
    earlier = sorted(d for d in days if 1 <= (today - d).days <= 6)
    if len(earlier) >= MAX_ALERT_DAYS:
        return stop('Already %d alert days in the last 7 (%s); the limit is %d.' % (len(earlier), ', '.join(d.strftime('%a %b ') + str(d.day) for d in earlier), MAX_ALERT_DAYS), 'limit')
    weekly_days = [d for d in sorted(eastern_day(instant(e['at'])) for e in log if e['group'] == WEEKLY) if 0 <= (today - d).days <= 6]
    # The groups still waiting for today's alert (the weekly group only when its 7 days are over).
    waiting = [g for g in GROUPS if g not in done and not (g == WEEKLY and weekly_days)]
    if not early:
        try:
            made = instant(feed.get('generatedAt'))
        except ValueError:
            made = None
        # A file this new may not be what phones get yet; the next run, minutes from now, sends.
        if made is not None and dt.timedelta(0) <= now - made < SETTLE and end - now >= SETTLE_UNTIL:
            return stop('The deals file was published minutes ago; the next run sends, once phones can see it.', 'just-published')

    reasons, fit, ids = {}, [], set()
    for offer in feed['offers']:
        why = unfit(offer, now)
        if why is None and offer['id'] in ids:
            why = 'listed twice'
        if why:
            reasons[why] = reasons.get(why, 0) + 1
            continue
        ids.add(offer['id'])
        fit.append(offer)
    if not fit:
        none = 'No deal qualifies tonight: ' + (', '.join('%d %s' % (n, w) for w, n in sorted(reasons.items())) or 'the feed has no offers') + '.'
        if not done:
            return stop(none, 'no-deal')
        if waiting:
            out['skipped'].append('Still without today\'s alert: %s. %s' % (', '.join(waiting), none))
        return stop('An alert already went out today.', 'sent-today')
    ranked = sorted(fit, key=lambda o: (-o['quality'], -percent_off(o), o['id']))
    sent = {g: {e['dealId'] for e in log if e['group'] == g} for g in GROUPS}

    def pick(group, pool):
        return next((o for o in pool if o['id'] not in sent[group]), None)

    def add(group, offer, why):
        body, text = message(group, offer, now)
        out['alerts'].append({'group': group, 'dealId': offer['id'], 'title': offer['title'], 'why': why, 'preview': text, 'message': body})

    for group in GROUPS:
        if group in done:
            continue            # it has today's alert: never a second one the same day
        if group == ALL:
            offer, why = pick(group, ranked), 'overall best'
        elif group == WEEKLY:
            if weekly_days:
                out['skipped'].append('%s: its one alert in 7 days went out %s.' % (group, weekly_days[-1].strftime('%a %b ') + str(weekly_days[-1].day)))
                continue
            offer, why = pick(group, ranked), 'overall best'
        else:
            category = next(c for c in CATEGORIES if 'deals-' + c.lower() == group)
            offer, why = pick(group, [o for o in ranked if o['category'] == category]), 'best in ' + category
            if offer is None:
                offer, why = pick(group, ranked), 'overall best (no new %s deal qualifies)' % category
        if offer is None:
            out['skipped'].append('%s: every qualifying deal was already sent to it.' % group)
            continue
        add(group, offer, why)
    if out['alerts']:
        # After this the evening window is over, or a message would already be past its own delivery limit.
        limit = min(int(a['message']['message']['apns']['headers']['apns-expiration']) for a in out['alerts'])
        out['sendBy'] = iso(min(end, dt.datetime.fromtimestamp(limit, dt.timezone.utc)))
    elif done:
        out['skipped'].append('An alert already went out today.')
        out['nothing'] = 'sent-today'
    else:
        out['nothing'] = 'no-deal'      # deals qualify, but every group has already had each of them
    return out


def record(feed_path, plan_path, sent_at, now, given_clock, only=None):
    """`sent_at` None means "when the plan was made": a plan is made inside the send window and sent right
    after, so that is the right evening even when the recording happens the next morning.
    `only`: the groups that were actually sent, when not all of the plan went out."""
    feed = load_feed(feed_path)
    try:
        planned = json.loads(Path(plan_path).read_bytes())
        made = instant(planned['plannedAt'])
        alerts = planned['alerts']
        if not isinstance(alerts, list) or not all(isinstance(a, dict) for a in alerts):
            raise ValueError
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit('Cannot read the plan file %s (%s); nothing written.' % (plan_path, str(e) or 'bad shape'))
    if not alerts:
        raise SystemExit('That plan has no alerts; nothing written.')
    if only is not None:
        missing = [g for g in only if g not in [a.get('group') for a in alerts]]
        if missing or not only or len(set(only)) != len(only):
            raise SystemExit('--groups must name groups in that plan, each once (not in it: %s); nothing written.' % (', '.join(missing) or 'none'))
        alerts = [a for a in alerts if a.get('group') in only]
    if sent_at is None:
        sent_at = made
    groups = [a.get('group') for a in alerts]
    if any(g not in GROUPS for g in groups) or len(set(groups)) != len(groups) or \
            not all(isinstance(a.get('dealId'), str) and DEAL_ID.fullmatch(a['dealId']) for a in alerts):
        raise SystemExit('That plan names an unknown group, a group twice or a bad deal id; nothing written.')
    if planned.get('clock') != 'real' and not given_clock:
        raise SystemExit('That plan was made with a test time (--now); it is not recorded. Nothing written.')
    if sent_at > now + CLOCK_ALLOWANCE:
        raise SystemExit('The sent time is in the future; nothing written.')
    if sent_at < made - CLOCK_ALLOWANCE or sent_at - made > dt.timedelta(hours=24):
        raise SystemExit('The sent time must be within a day after the plan was made (%s); nothing written.' % planned['plannedAt'])
    if now - sent_at > dt.timedelta(days=LOG_DAYS):
        raise SystemExit('That send is older than the %d days the log keeps; nothing written.' % LOG_DAYS)
    try:
        send_by = instant(planned['sendBy'])
    except (KeyError, ValueError):
        raise SystemExit('That plan does not say by when it had to be sent; make a new plan. Nothing written.')
    if sent_at > send_by + CLOCK_ALLOWANCE:
        raise SystemExit('That plan had to be sent by %s; a later send is not recorded as this plan. Nothing written.' % planned['sendBy'])
    log, old, bad = clean_alerts(feed.get('alerts'), now)
    # The same plan recorded twice (on any day) would count as a second alert day.
    again = sorted({a['group'] for a in alerts for e in log if e['group'] == a['group'] and e['dealId'] == a['dealId']})
    if again:
        raise SystemExit('Already in the log (same deal to the same group): %s. Nothing written.' % ', '.join(again))
    day = eastern_day(sent_at)
    clash = sorted({a['group'] for a in alerts for e in log if e['group'] == a['group'] and eastern_day(instant(e['at'])) == day})
    if clash:
        raise SystemExit('Already recorded for %s: %s. Nothing written.' % (day.strftime('%a %b ') + str(day.day), ', '.join(clash)))
    added = [{'at': iso(sent_at), 'group': a['group'], 'dealId': a['dealId']} for a in alerts]
    log, older, _ = clean_alerts(log + added, now)
    updated = dict(feed)
    updated['alerts'] = log
    data = json.dumps(updated, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
    # Only the log may differ: the deals, their revision and their build time are the publisher's.
    again = json.loads(data)
    if {k: v for k, v in again.items() if k != 'alerts'} != {k: v for k, v in feed.items() if k != 'alerts'} or again['alerts'] != log:
        raise SystemExit('Internal check failed: more than the alert log would change. Nothing written.')
    write_atomic(feed_path, data)
    result = {'feedFile': str(Path(feed_path).resolve()), 'recorded': added, 'alertsInLog': len(log),
              'droppedOld': old + older, 'droppedUnreadable': bad, 'revision': feed.get('revision'),
              'next': 'Commit and push this file for the app to see the log.'}
    if planned.get('feedRevision') != feed.get('revision'):
        result['note'] = 'This feed file is a different batch (revision %s) from the one the plan was made from (%s). The log was still recorded.' % (feed.get('revision'), planned.get('feedRevision'))
    return result


def unrecord(feed_path, plan_path, groups, now):
    """Take back the log lines `record` wrote for a plan, for groups whose send then failed.

    Used by the scheduled job, which writes the log before it sends. Only lines with exactly that plan's
    time, group and deal are removed; only the log changes. Returns how many lines were removed.
    """
    feed = load_feed(feed_path)
    try:
        planned = json.loads(Path(plan_path).read_bytes())
        at = iso(instant(planned['plannedAt']))
        named = [a for a in planned['alerts'] if a['group'] in groups]
        wanted = {(at, a['group'], a['dealId']) for a in named}
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise SystemExit('Cannot read the plan file %s (%s); nothing written.' % (plan_path, str(e) or 'bad shape'))
    if not groups or len(set(groups)) != len(groups) or len(named) != len(groups) or len(wanted) != len(groups):
        raise SystemExit('The groups to take back must be groups in that plan, each once; nothing written.')
    log, _, _ = clean_alerts(feed.get('alerts'), now)
    kept = [e for e in log if (e['at'], e['group'], e['dealId']) not in wanted]
    if len(kept) == len(log):
        return 0
    updated = dict(feed)
    updated['alerts'] = kept
    data = json.dumps(updated, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
    again = json.loads(data)
    if {k: v for k, v in again.items() if k != 'alerts'} != {k: v for k, v in feed.items() if k != 'alerts'} or again['alerts'] != kept:
        raise SystemExit('Internal check failed: more than the alert log would change. Nothing written.')
    write_atomic(feed_path, data)
    return len(log) - len(kept)


def restore(feed_path, lines, now):
    """Put log lines back into the feed file that are missing from it. Returns how many were added.

    The scheduled job keeps its own list of what it sent, in a file the publisher never writes. If a newly
    published feed file lost some of those lines, this adds them again. Only the log changes.
    """
    feed = load_feed(feed_path)
    log, _, _ = clean_alerts(feed.get('alerts'), now)
    merged, _, _ = clean_alerts(log + [e for e in lines if isinstance(e, dict)], now)
    if merged == log:
        return 0
    updated = dict(feed)
    updated['alerts'] = merged
    data = json.dumps(updated, ensure_ascii=False, separators=(',', ':')).encode() + b'\n'
    again = json.loads(data)
    if {k: v for k, v in again.items() if k != 'alerts'} != {k: v for k, v in feed.items() if k != 'alerts'} or again['alerts'] != merged:
        raise SystemExit('Internal check failed: more than the alert log would change. Nothing written.')
    write_atomic(feed_path, data)
    return len(merged) - len(log)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('feed', type=Path, help='local copy of verified-deals.json')
    ap.add_argument('--out', type=Path, metavar='PLAN.json', help='where to write the plan')
    ap.add_argument('--record', type=Path, metavar='PLAN.json', help='add a sent plan to the feed file\'s alert log')
    ap.add_argument('--sent-at', metavar='ISO', help='with --record: when it was sent (default: when the plan was made)')
    ap.add_argument('--groups', metavar='A,B', help='with --record: only these groups of the plan were sent')
    ap.add_argument('--now', metavar='ISO', help='testing: use this as the current time')
    a = ap.parse_args()
    if a.record and a.out:
        ap.error('--out is for planning; it cannot be combined with --record.')
    if (a.sent_at or a.groups) and not a.record:
        ap.error('--sent-at and --groups only make sense with --record.')
    try:
        now = instant(a.now) if a.now else dt.datetime.now(dt.timezone.utc)
        sent_at = instant(a.sent_at) if a.sent_at else None
    except ValueError:
        ap.error('times look like 2026-12-08T01:30:00Z')
    if a.record:
        only = [g.strip() for g in a.groups.split(',')] if a.groups is not None else None
        print(json.dumps(record(a.feed, a.record, sent_at, now, bool(a.now), only), indent=2, ensure_ascii=False))
        return
    result = plan(load_feed(a.feed), now)
    result['clock'] = 'given' if a.now else 'real'
    out = a.out or ROOT/'deal-alert-plan-latest.json'
    if not out.parent.is_dir():
        raise SystemExit('The folder for %s does not exist.' % out)
    write_atomic(out, json.dumps(result, indent=2, ensure_ascii=False).encode() + b'\n')
    print(json.dumps({'plannedAt': result['plannedAt'], 'sendWindow': result['sendWindow']['eastern'],
                      'alerts': [{k: x[k] for k in ('group', 'dealId', 'why', 'preview')} for x in result['alerts']],
                      'skipped': result['skipped'], 'sendBy': result.get('sendBy'), 'planFile': str(out.resolve()),
                      'note': 'Nothing was sent. This file only lists what to send.' if result['alerts'] else 'Nothing to send.'},
                     indent=2, ensure_ascii=False))


if __name__ == '__main__':
    main()
