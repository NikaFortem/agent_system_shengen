import collections
import json
import re
import statistics
import sys
from datetime import date

C = {'IT': r'итал|italy|vms', 'ES': r'испан|bls', 'FR': r'франц|france', 'GR': r'грец|грек', 'HU': r'венгр',
     'DE': r'герман', 'BG': r'болгар', 'NL': r'нидерл', 'CH': r'швейц', 'CY': r'кипр', 'FI': r'финл'}
CITY = {'Москва': r'москв|мск', 'Санкт-Петербург': r'спб|петербург|питер', 'Екатеринбург': r'екатеринб',
        'Казань': r'казан', 'Новосибирск': r'новосиб', 'Краснодар': r'краснодар'}
MON = {'январ': 1, 'феврал': 2, 'март': 3, 'апрел': 4, 'ма[йя]': 5, 'июн': 6, 'июл': 7,
       'август': 8, 'сентябр': 9, 'октябр': 10, 'ноябр': 11, 'декабр': 12}


def dates(text, year):
    out = []
    for m in re.finditer(r'(\d{1,2})\.(\d{1,2})(?:\.(\d{2,4}))?', text):
        day, month, raw_year = int(m[1]), int(m[2]), m[3]
        item_year = int(raw_year) + (2000 if raw_year and len(raw_year) == 2 else 0) if raw_year else year
        try:
            out.append((m.start(), date(item_year, month, day)))
        except ValueError:
            pass
    for m in re.finditer(r'(\d{1,2})\s+(' + '|'.join(MON) + r')\w*', text):
        month = next(v for k, v in MON.items() if re.match(k, m[2]))
        try:
            out.append((m.start(), date(year, month, int(m[1]))))
        except ValueError:
            pass
    return sorted(out)


# Отказ, который относится не к этой заявке: визовая история, чужие случаи, «отказной слот».
_NOT_THIS_REFUSAL = [
    r'(?:до этого|ранее|раньше|год назад|в прошлом году|визов\w*\s+истори\w*|за последние)[^.!?\n]{0,60}отказ\w*',
    r'отказ\w*[^.!?\n]{0,25}(?:год назад|в прошлом году|ранее)',
    r'(?:после|вероятность|риск|боюсь|боял\w*|без)\s+отказ\w*',
    r'предыдущ\w*[^.!?\n]{0,40}отказ\w*',
    r'(?:по|про)\s+отказам',
    r'отказов\s+не',
    r'(?:один|два|три|\d+)\s+отказ\w*\s+от',
    r'отказн\w+',
    r'(?:в\s+(?:январе|феврале|марте|апреле|мае|июне|июле|августе|сентябре|октябре|ноябре|декабре)|этого года|'
    r'прошлого года)[^.!?\n]{0,80}отказ\w*',
    r'имели\s+отказ\w*', r'к\s+отказам', r'отказ\w*\s+других',
]
_APPROVAL = (r'одобр|вклеил|вклеен|вклейк|проставл|выдал|выдан|выдач|\bдали\b|получил\w*|получен|получение|'
             r'виз\w*\s+готов|паспорт\w*\s+готов|готовност|пришла!|'
             r'готов\w*\s+к\s+выдач|о\s+готовности|забрал|ees[^.\n]{0,15}ok|е[еэ]с[^.\n]{0,15}ок')
_PEOPLE = r'(?:мне|мужу|жене|сыну|дочери|маме|папе|ребенку|ребёнку|подруге|другу)'
_SPLIT = (rf'{_PEOPLE}[^.!?\n]{{0,40}}(?:выдали|дали|одобрили)[^.!?\n]{{0,60}}{_PEOPLE}[^.!?\n]{{0,20}}отказ|'
          rf'{_PEOPLE}[^.!?\n]{{0,20}}отказ[^.!?\n]{{0,60}}{_PEOPLE}[^.!?\n]{{0,40}}(?:выдали|дали|одобрили)')


def classify_outcome(text):
    """Итог текущей заявки: approved / refused / mixed (в одной семье разные решения) / None.

    Отказы из визовой истории («год назад отказ от Испании») и слова вроде «отказной слот» не считаются.
    Если в тексте есть и выдача, и текущий отказ, побеждает отказ: паспорт «выдают» и при отказе.
    """
    text = (text or '').lower()
    if re.search(_SPLIT, text):
        return 'mixed'
    current = text
    for pattern in _NOT_THIS_REFUSAL:
        current = re.sub(pattern, ' ', current)
    if re.search(r'отказ', current):
        return 'refused'
    if re.search(_APPROVAL, text):
        return 'approved'
    return None


def extract(source):
    cases = []
    for message in source:
        text = message['text'].lower()
        posted = date(int(message['date'][6:10]), int(message['date'][3:5]), int(message['date'][:2]))
        country = next((k for k, value in C.items() if re.search(value, text)), None)
        city = next((k for k, value in CITY.items() if re.search(value, text)), None)
        outcome = classify_outcome(text)
        submitted_marker = re.search(r'(подач|подал|подавал|сдал|сдавал|био)', text)
        all_dates = [item for _, item in dates(text, posted.year) if item <= posted]
        submitted = None
        if submitted_marker:
            after = [item for pos, item in dates(text, posted.year)
                     if pos > submitted_marker.start() and item <= posted]
            submitted = after[0] if after else None
        if submitted and submitted > posted:
            submitted = submitted.replace(year=submitted.year - 1)
        decided = max(all_dates) if all_dates else None
        days = (decided - submitted).days if submitted and decided and decided > submitted else None
        explicit_days = re.search(r'(\d{2,3})\s*(?:календарн\w*\s*)?(?:дн|день)', text)
        if not days and explicit_days:
            days = int(explicit_days[1])
        entries = ('multiple' if re.search(r'мульт|многократ', text)
                   else 'single' if re.search(r'однократ|под даты|строго', text) else None)
        cases.append({'id': message['id'], 'posted': str(posted), 'country': country, 'city': city,
                      'outcome': outcome, 'submitted': str(submitted) if submitted else None,
                      'processing_days': days, 'entries': entries,
                      'link': message['link'], 'text': message['text'][:600]})
    return cases


def main(argv=None):
    argv = argv or sys.argv[1:]
    source = json.load(open(argv[0], encoding='utf-8'))
    cases = extract(source)
    json.dump(cases, open(argv[1], 'w', encoding='utf-8'), ensure_ascii=False, indent=1)
    present = lambda key: sum(case[key] is not None for case in cases)
    print(len(cases), {key: present(key) for key in ['country', 'city', 'outcome', 'submitted',
                                                     'processing_days', 'entries']})
    full = [case for case in cases if case['country'] and case['outcome'] and case['processing_days']]
    print('country+outcome+days:', len(full))
    by = collections.defaultdict(list)
    for case in full:
        if 3 <= case['processing_days'] <= 150:
            by[case['country']].append(case['processing_days'])
    for key, values in sorted(by.items(), key=lambda item: -len(item[1])):
        print(key, len(values), 'median', statistics.median(values))


if __name__ == '__main__':
    main()
