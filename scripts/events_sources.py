import datetime as dt
import html
import json
import re
import sys
import requests

from common import ROOT, load_offers, offer_id, today, update_offers
from llm import ask_llm
from verify import UA, link_ok

API_URL = 'https://api.visitkosice.org/api/current-events'
SEEN_FILE = ROOT / 'data' / 'events_seen.json'
KIDS_SENIOR_RE = re.compile(
    r'(?i)(bábkov[éa]|pre deti|kidlab|rozprávk|senior-friendly|dôchodc|matersk|detské|deti od \d|pre najmenších|tábor pre deti)'
)
FREE_RE = re.compile(r'(?i)(voľn[ýáé]|zadarmo|\bfree\b|dobrovoľn|bezplatn|\b0\s*(?:€|eur))')

EVENT_EVAL_SYS = (
    'Ты — фокус-группа студентов из Кошице (18–26 лет, TUKE / UPJŠ), которая отбирает события с афиши Visit Košice в канал.\n'
    'Оцени событие по 3-зонной шкале:\n'
    '1. ЗЕЛЁНАЯ ЗОНА (0–5 €, Vstup voľný, Dobrovoľné vstupné, 1 EUR): принимай (score 82–95), если это интересно молодым студентам (студенческое/инди-кино, день за 1 € в галерее/музее, бесплатный концерт, образовательная/карьерная ярмарка, книжный/языковой клуб, джаз/музыкальный вечер, городской фестиваль). Отклоняй узкие детские, школьные и пенсионные мероприятия.\n'
    '2. ЖЁЛТАЯ ЗОНА (6–15 €): принимай ТОЧЕЧНО (score 76–85), ТОЛЬКО если это заметное общегородское, благотворительное или атмосферное событие с явной ценностью (благотворительный забег с подарками/пакетом участника, крупный сезонный фестиваль, особая студенческая вечеринка). Обычные коммерческие концерты, спектакли и платные мастер-классы за 6–15 € отклоняй.\n'
    '3. КРАСНАЯ ЗОНА (> 15 € или непонятный коммерческий билет без студенческой выгоды): отклоняй (accept=false).\n'
    'Отвечай ТОЛЬКО JSON: {"accept": true|false, "score": 0-100, "zone": "green"|"yellow"|"red", "reason": "одна короткая фраза"}'
)

EVENT_WRITE_SYS = (
    'Ты — друг-старшекурсник из Кошице, который коротко, легко и по-дружески на «ты» советует студенту, куда сходить в городе.\n'
    'Сделай карточку на 4 языках: uk, ru, en, sk (строго по фактам события, ничего не выдумывая).\n'
    'Правила:\n'
    '- Заголовок до 70 символов: «[Оригинальное название события] — [главная выгода/суть в 2–4 словах]» (например: «Kino Debut — студентське кіно за донат», «Prvá streda v galérii — вхід за 1 €»). Оригинальное название события сохраняй.\n'
    '- Текст — ровно 2 коротких предложения на «ты» (до 200 символов, без переносов строки):\n'
    '  1) Что за событие, когда (дата/время) и где (оригинальное название площадки/улицы в Кошице).\n'
    '  2) Сколько стоит вход (бесплатно / донат / 1 € / 12 € с подарками и т.д.) и что сделать.\n'
    '- ЗАПРЕЩЕНЫ канцеляризмы («составляет», «предоставляется», «мероприятие проводится», «вход осуществляется», «приглашаем вас»).\n'
    '- Начинай заголовок и текст в каждом языке с заглавной буквы. Не вставляй ссылки.\n'
    'Отвечай ТОЛЬКО JSON: {"title": {"uk": "", "ru": "", "en": "", "sk": ""}, "text": {"uk": "", "ru": "", "en": "", "sk": ""}}'
)


def _load_seen():
    if SEEN_FILE.exists():
        return json.loads(SEEN_FILE.read_text(encoding='utf-8'))
    return {}


def _save_seen(seen):
    SEEN_FILE.parent.mkdir(exist_ok=True)
    SEEN_FILE.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding='utf-8')


def _clean_html(s):
    txt = re.sub(r'<[^>]+>', ' ', s or '')
    return ' '.join(html.unescape(txt).split())


def _parse_price(ev):
    """Extract normalized price_text and lowest EUR float (or None) from Visit Košice event."""
    desc = (ev.get('no_tickets_description') or '').strip()
    if not desc and ev.get('tickets'):
        prices = []
        for t in ev['tickets']:
            if isinstance(t, dict) and t.get('price') is not None:
                try:
                    prices.append(float(str(t['price']).replace(',', '.')))
                except ValueError:
                    pass
        if prices:
            lo = min(prices)
            desc = f"{lo:g} €"
    if FREE_RE.search(desc):
        return desc or 'Vstup voľný', 0.0
    m = re.search(r'(\d+(?:[.,]\d+)?)\s*(?:€|eur\b)', desc, re.I)
    if m:
        return desc, float(m.group(1).replace(',', '.'))
    return desc, None


def _norm_title(title):
    return re.sub(r'[^a-z0-9]+', '', (title or '').lower())


def fetch_upcoming_events(today_d):
    """Fetch upcoming events within 14 days from api.visitkosice.org across up to 4 pages."""
    t_s = today_d.isoformat()
    horizon_s = (today_d + dt.timedelta(days=14)).isoformat()
    events = []
    seen_slugs = set()
    for page in range(1, 5):
        r = requests.get(
            API_URL,
            params={'event_start_date': t_s, 'page': page},
            headers=UA,
            timeout=15,
        )
        if r.status_code != 200:
            break
        data = r.json() or {}
        rows = data.get('results') or []
        if not rows:
            break
        for ev in rows:
            slug = ev.get('slug')
            if not slug or slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            sd = ev.get('start_date')
            ed = ev.get('end_date') or sd
            if not sd or not ed or ed < t_s:
                continue
            if sd > horizon_s:
                continue
            events.append(ev)
        if not data.get('next'):
            break
    return events


def main():
    dry_run = '--dry-run' in sys.argv
    recheck = '--recheck' in sys.argv
    limit = 6
    if '--limit' in sys.argv:
        limit = int(sys.argv[sys.argv.index('--limit') + 1])

    t_d = today()
    t_s = t_d.isoformat()
    existing = load_offers()
    have_ids = {o['id'] for o in existing}
    have_titles = {_norm_title(o['title'].get('sk') or o['title'].get('uk')) for o in existing if o.get('category') == 'events'}
    seen = _load_seen()

    raw_events = fetch_upcoming_events(t_d)
    print(f'Visit Košice API: {len(raw_events)} upcoming events in 14d window')

    # Deduplicate repeated runs of same title within batch (keep earliest start_date)
    raw_events.sort(key=lambda e: (e.get('start_date') or '9999', e.get('time') or ''))
    batch_titles = set()
    added = []
    yellow_count = 0

    for ev in raw_events:
        if len(added) >= limit:
            break
        slug = ev['slug']
        title = (ev.get('title') or '').strip()
        link = f'https://visitkosice.org/podujatia/{slug}'
        oid = offer_id(link)
        if oid in have_ids:
            continue
        nt = _norm_title(title)
        if nt in have_titles or nt in batch_titles:
            continue
        if not recheck and slug in seen:
            continue

        gp = ev.get('google_place') or {}
        venue = (gp.get('name_override') or gp.get('name') or '').strip()
        addr = (gp.get('address_override') or gp.get('address') or '').strip()
        short_d = _clean_html(ev.get('short_description'))
        full_d = _clean_html(ev.get('description'))
        price_text, numeric_eur = _parse_price(ev)
        sd = ev.get('start_date')
        ed = ev.get('end_date') or sd

        if numeric_eur is not None and numeric_eur > 15.0:
            print(f'  skip >15€ ({price_text}): {title}')
            seen[slug] = {'ts': t_s, 'status': 'skip', 'why': f'price {numeric_eur} > 15'}
            continue
        if KIDS_SENIOR_RE.search(f'{title} {venue} {short_d}'):
            print(f'  skip kids/senior: {title}')
            seen[slug] = {'ts': t_s, 'status': 'skip', 'why': 'kids/senior filter'}
            continue

        payload = {
            'today': t_s,
            'title': title,
            'start_date': sd,
            'end_date': ed,
            'time': ev.get('time'),
            'venue': venue,
            'address': addr,
            'price_text': price_text or 'не указано',
            'numeric_eur': numeric_eur,
            'short_description': short_d,
            'description': full_d[:2200],
        }
        ev_res = ask_llm('scout', payload, retries=1, system=EVENT_EVAL_SYS)
        if not ev_res or not ev_res.get('accept') or int(ev_res.get('score') or 0) < 75:
            why = (ev_res or {}).get('reason') or 'rejected by focus-group'
            print(f"  ❌ reject ({(ev_res or {}).get('score', 0)}): {title} -> {why}")
            seen[slug] = {'ts': t_s, 'status': 'skip', 'why': str(why)[:160]}
            continue

        zone = (ev_res.get('zone') or '').lower()
        if zone == 'yellow' or (numeric_eur is not None and numeric_eur > 5.0):
            if yellow_count >= 2:
                print(f'  skip yellow cap reached: {title}')
                continue

        if not dry_run and not link_ok(link):
            print(f'  skip link_ok=False: {link}')
            continue

        post = ask_llm('writer', payload, retries=1, system=EVENT_WRITE_SYS)
        if not post or not isinstance(post.get('title'), dict) or not isinstance(post.get('text'), dict):
            print(f'  ⚠️ writer failed: {title}')
            continue
        if not all((post['title'].get(l) and post['text'].get(l)) for l in ('uk', 'ru', 'en', 'sk')):
            print(f'  ⚠️ incomplete 4-lang post: {title}')
            continue

        worth_val = price_text or ('0 €' if numeric_eur == 0 else (f'{numeric_eur:g} €' if numeric_eur is not None else None))
        offer = {
            'id': oid,
            'title': {l: str(post['title'][l]).strip()[:100] for l in ('uk', 'ru', 'en', 'sk')},
            'text': {l: (lambda s: (s[:1].upper() + s[1:]) if s else s)(' '.join(str(post['text'][l]).split())[:350]) for l in ('uk', 'ru', 'en', 'sk')},
            'category': 'events',
            'link': link,
            'source': 'visitkosice',
            'found_at': t_s,
            'expires_at': ed,
            'score': int(ev_res['score']),
            'worth': worth_val,
            'status': 'pending',
        }
        added.append(offer)
        batch_titles.add(nt)
        if zone == 'yellow' or (numeric_eur is not None and numeric_eur > 5.0):
            yellow_count += 1
        seen[slug] = {'ts': t_s, 'status': 'ok', 'zone': zone or 'green', 'why': str(ev_res.get('reason', ''))[:160]}
        print(f"  ✅ ACCEPT ({offer['score']}, {zone or 'green'}) {sd} | {offer['title']['uk']} | {worth_val} | {link}")

    if not dry_run:
        _save_seen(seen)
        if added:
            def merge(cur):
                ids = {o['id'] for o in cur}
                for o in added:
                    if o['id'] not in ids:
                        cur.append(o)
                        ids.add(o['id'])
            update_offers(merge)
    print(f'Итого добавлено событий в pending: {len(added)}')


if __name__ == '__main__':
    main()
