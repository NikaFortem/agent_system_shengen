"""Минимальный веб-интерфейс: дашборд + чат с агентом и карточкой подтверждения.

streamlit run app.py
"""
import json
from datetime import date

import altair as alt
import pandas as pd
import streamlit as st

from visa_agent import tools
from visa_agent.agent import Agent, PendingConfirmation
from visa_agent.config import load_config
from visa_agent.data import CITY_EC, COUNTRY_NAMES, COUNTRY_RU, VisaStore
from visa_agent.difficulty import FORMULA, WEIGHTS, difficulty
from visa_agent.tools import Session, ru_date
from visa_agent.security import finalize, tool_text
from visa_agent.tracing import Collector, format_steps

st.set_page_config(page_title="Шенген-аналитика", page_icon="🛂", layout="wide")
cfg = load_config()


@st.cache_data
def load_frames():
    cases = pd.DataFrame(json.load(open(cfg["data"]["cases"], encoding="utf-8")))
    ec = pd.read_csv(cfg["data"]["ec_stats"])
    return cases, ec


@st.cache_resource
def load_store():
    return VisaStore(cfg["data"]["cases"], cfg["data"]["ec_stats"])


@st.cache_data
def difficulty_table(today):
    """Индекс по всем странам со статистикой ЕК. Тот же код, что у агента (visa_agent/difficulty.py)."""
    return {code: difficulty(load_store(), code, today) for code in COUNTRY_NAMES}


cases_all, ec = load_frames()
DIFF = {k: v for k, v in difficulty_table(date.today()).items() if v}
OUTCOME_RU = {"approved": "одобрено", "refused": "отказ", "mixed": "разные решения в семье"}
tab_dash, tab_country, tab_chat = st.tabs(["📊 Дашборд", "🌍 Страна", "💬 Чат с агентом"])

# ------------------------------------------------------------------ дашборд
with tab_dash:
    st.header("Шенген для граждан РФ: сроки и отказы")
    years = sorted(cases_all.posted.str[:4].unique(), reverse=True)
    period = st.radio("Кейсы из чата за", years + ["все годы"], horizontal=True)
    cases = cases_all if period == "все годы" else cases_all[cases_all.posted.str.startswith(period)]
    st.caption(f"Сроки рассмотрения — отчёты #статистика из @schengen_chat ({period}; всего в базе "
               f"{cases_all.posted.min()} — {cases_all.posted.max()}). "
               "Отказы и мультивизы — статистика Еврокомиссии по консульствам в России за 2025 год.")
    ec_c = ec.groupby("schengen_state")[["applications", "issued", "refused", "multiple_entry_issued"]].sum()
    ec_c["Отказов, %"] = (100 * ec_c.refused / ec_c.applications).round(1)
    ec_c["Мультивиз, %"] = (100 * ec_c.multiple_entry_issued / ec_c.issued).round(1)
    proc = cases.dropna(subset=["processing_days"]).groupby("country").processing_days.agg(["median", "count"])
    rows = []
    for code, name in COUNTRY_NAMES.items():
        if name in ec_c.index:
            r = ec_c.loc[name]
            rows.append({"Страна": COUNTRY_RU[code], "Заявлений 2025": int(r.applications),
                         "Отказов, %": r["Отказов, %"], "Мультивиз, %": r["Мультивиз, %"],
                         "Медиана рассмотрения, дн.": proc.loc[code, "median"] if code in proc.index and proc.loc[code, "count"] >= 5 else None,
                         "Кейсов в чате": int(proc.loc[code, "count"]) if code in proc.index else 0,
                         "Индекс сложности": DIFF[code]["index"] if code in DIFF else None})
    df = pd.DataFrame(rows).sort_values("Заявлений 2025", ascending=False)

    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Заявлений из РФ, 2025", f"{int(ec.applications.sum()):,}".replace(",", " "))
    k2.metric("Доля отказов, 2025", f"{100 * ec.refused.sum() / ec.applications.sum():.1f}%")
    k3.metric("Кейсов из чата", len(cases))
    k4.metric("Медиана рассмотрения (все)", f"{cases.processing_days.median():.0f} дн.")

    def hbar(data, value_col, title):
        """Горизонтальные столбцы по убыванию. Простые имена полей: точки и запятые ломают Vega-Lite."""
        d = pd.DataFrame({"country": data["Страна"], "value": pd.to_numeric(data[value_col], errors="coerce")}).dropna()
        return (alt.Chart(d).mark_bar(color="#5b8def")
                .encode(x=alt.X("value:Q", title=title), y=alt.Y("country:N", sort="-x", title=None),
                        tooltip=[alt.Tooltip("country:N", title="Страна"), alt.Tooltip("value:Q", title=title)])
                .properties(height=alt.Step(34)))          # фиксированная высота строки — подписи не прячутся

    st.subheader("Индекс сложности подачи, 0–100 (больше — сложнее)")
    idx = df[df["Заявлений 2025"] > 1000].assign(
        basis=lambda x: x["Страна"].map({COUNTRY_RU[c]: ("с данными чата" if "processing" in v["parts"]
                                                         else "только ЕК") for c, v in DIFF.items()}))
    st.altair_chart(alt.Chart(idx).mark_bar().encode(
        x=alt.X("Индекс сложности:Q", title="Индекс", scale=alt.Scale(domain=[0, 100])),
        y=alt.Y("Страна:N", sort="-x", title=None),
        color=alt.Color("basis:N", title="Из чего посчитан", legend=alt.Legend(orient="bottom"),
                        scale=alt.Scale(range=["#5b8def", "#b8c7e6"])),
        tooltip=["Страна:N", "Индекс сложности:Q", alt.Tooltip("basis:N", title="Из чего посчитан")])
        .properties(height=alt.Step(30)), width="stretch")
    st.caption(f"Страны с числом заявлений из РФ больше 1000. Формула: {FORMULA}. Сроки — за последние 365 дней, "
               "без фильтра по году выше. Подробно по стране — вкладка «Страна».")

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Доля отказов, % (ЕК 2025)")
        st.altair_chart(hbar(df[df["Заявлений 2025"] > 1000], "Отказов, %", "Отказов, %"), width="stretch")
        st.caption("Страны с числом заявлений из РФ больше 1000.")
    with c2:
        st.subheader("Медиана рассмотрения, дней (чат)")
        st.altair_chart(hbar(df, "Медиана рассмотрения, дн.", "Дней"), width="stretch")
        st.caption("Только страны, где в чате не меньше 5 кейсов со сроком.")
    st.subheader("Сводная таблица")
    st.dataframe(df, hide_index=True, width="stretch")

    st.subheader("Кейсы из чата")
    f1, f2 = st.columns(2)
    sel_c = f1.selectbox("Страна", ["Все"] + sorted(cases.country.unique()), format_func=lambda c: COUNTRY_RU.get(c, c))
    sel_o = f2.selectbox("Решение", ["Все", "approved", "refused", "mixed"])
    view = cases if sel_c == "Все" else cases[cases.country == sel_c]
    view = view if sel_o == "Все" else view[view.outcome == sel_o]
    st.dataframe(view[["posted", "country", "city", "outcome", "submitted", "processing_days", "source", "excerpt"]],
                 hide_index=True, width="stretch",
                 column_config={"source": st.column_config.LinkColumn("Сообщение")})

# ------------------------------------------------------------------ страница страны
with tab_country:
    order = sorted(DIFF, key=lambda c: -load_store().ec_stats(c)["applications"])
    f1, f2 = st.columns([2, 1])
    code = f1.selectbox("Страна", order, format_func=lambda c: COUNTRY_RU[c], key="country_page")
    cities = sorted(c for c in cases_all[cases_all.country == code].city.dropna().unique())
    city = f2.selectbox("Город подачи", ["Все города"] + cities, key="country_city")
    city = None if city == "Все города" else city
    d, store = DIFF[code], load_store()
    ec_country = store.ec_stats(code)
    st.header(f"{COUNTRY_RU[code]}: индекс сложности {d['index']} из 100 — {d['level']}")

    stats = store.processing_stats(code, city, 365, date.today())
    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric("Индекс сложности", f"{d['index']} / 100")
    k2.metric(f"Медиана рассмотрения{', ' + city if city else ''}",
              f"{stats['median']:.0f} дн." if stats["n"] else "нет данных",
              help="По кейсам из чата за последние 365 дней")
    k3.metric("Кейсов со сроком за год", stats["n"])
    k4.metric("Отказов, ЕК 2025", f"{ec_country['refusal_rate_pct']}%")
    k5.metric("Мультивиз, ЕК 2025", f"{ec_country['multi_entry_share_pct']}%")

    st.subheader("Из чего сложен индекс")
    names = {"refusals": ("Отказы (ЕК 2025)", lambda p: f"{p['refusal_rate_pct']}%"),
             "processing": ("Срок рассмотрения (чат, 365 дн., вся страна)",
                            lambda p: f"{p['median_days']:.0f} дн. по {p['cases']} кейсам"),
             "single_entry": ("Однократные визы (ЕК 2025)", lambda p: f"мультивиз {p['multi_entry_share_pct']}%")}
    weight = sum(WEIGHTS[k] for k in d["parts"])
    st.table(pd.DataFrame([{"Часть": names[k][0], "Значение": names[k][1](d["parts"][k]),
                            "Балл 0–100": d["parts"][k]["score"], "Вес": f"{WEIGHTS[k] / weight:.2f}"}
                           for k in ("refusals", "processing", "single_entry") if k in d["parts"]]).set_index("Часть"))
    st.caption(f"Формула: {FORMULA}. " + " ".join(n[0].upper() + n[1:] + "." for n in d["notes"]))

    country_cases = cases_all[(cases_all.country == code) & (cases_all.city == city if city else True)]
    c1, c2 = st.columns(2)
    with c1:
        st.subheader("Срок рассмотрения по месяцам")
        by_month = (country_cases.dropna(subset=["processing_days"])
                    .assign(month=lambda x: x.posted.str[:7])
                    .groupby("month").processing_days.agg(["median", "count"]).reset_index())
        if len(by_month):
            st.altair_chart(alt.Chart(by_month).mark_bar(color="#5b8def").encode(
                x=alt.X("month:N", title="Месяц отчёта в чате"), y=alt.Y("median:Q", title="Медиана, дн."),
                tooltip=[alt.Tooltip("month:N", title="Месяц"), alt.Tooltip("median:Q", title="Медиана, дн."),
                         alt.Tooltip("count:Q", title="Кейсов")]), width="stretch")
            st.caption("Медиана по отчётам, опубликованным в этом месяце. Месяц с 1–2 кейсами — не тренд.")
        else:
            st.info("В чате нет кейсов со сроком рассмотрения по этой стране.")
    with c2:
        st.subheader("Консульства в России (ЕК 2025)")
        rows = ec[ec.schengen_state == COUNTRY_NAMES[code]].copy()
        rows["Отказов, %"] = (100 * rows.refused / rows.applications).round(1)
        rows["Мультивиз, %"] = (100 * rows.multiple_entry_issued / rows.issued).round(1)
        city_ru = {v: k for k, v in CITY_EC.items()}
        rows["city"] = rows.city.map(lambda c: city_ru.get(c, c.title()))
        st.dataframe(rows[["city", "applications", "Отказов, %", "Мультивиз, %"]]
                     .rename(columns={"city": "Город консульства", "applications": "Заявлений"})
                     .sort_values("Заявлений", ascending=False), hide_index=True, width="stretch")

    st.subheader(f"Последние кейсы из чата ({len(country_cases)})")
    ru = lambda v: pd.to_datetime(v).strftime("%d.%m.%Y") if isinstance(v, str) else "—"
    show = country_cases.sort_values("posted", ascending=False).head(20).assign(
        outcome=lambda x: x.outcome.map(OUTCOME_RU).fillna("—"), city=lambda x: x.city.fillna("—"),
        posted=lambda x: x.posted.map(ru), submitted=lambda x: x.submitted.map(ru))
    st.dataframe(show[["posted", "city", "outcome", "submitted", "processing_days", "source", "excerpt"]]
                 .rename(columns={"posted": "Отчёт", "city": "Город", "outcome": "Решение", "submitted": "Подача",
                                  "processing_days": "Дней", "excerpt": "Текст"}),
                 hide_index=True, width="stretch", column_config={"source": st.column_config.LinkColumn("Сообщение")})
    st.caption("Вопрос по своей ситуации можно задать агенту на вкладке «Чат с агентом».")

# ------------------------------------------------------------------ чат
with tab_chat:
    st.caption(f"Провайдер: **{cfg['provider']}** ({cfg['models'][cfg['provider']]}) — меняется в config.yaml")
    with st.sidebar:
        st.subheader("Отладка: подмена сбоев")
        if st.session_state.pop("reset_fault", False):
            st.session_state.fault = "нет"              # сбой действует только на один вопрос
        fault = st.selectbox("Сбой для следующего вопроса", ["нет", "get_country_metrics: timeout ×1",
                                                              "get_country_metrics: timeout ×2"], key="fault")
        st.caption("После вопроса переключатель сам вернётся в «нет».")
    if "agent" not in st.session_state:
        st.session_state.trace = Collector(cfg)          # те же шаги, что в trace API: токены, время, ₽
        st.session_state.agent = Agent(cfg, Session(user_id="web_user", today=date.today()),
                                       trace=st.session_state.trace)
        st.session_state.history, st.session_state.pending = [], None
    agent = st.session_state.agent

    # Цвета сообщений: только CSS по ключу контейнера. Текст модели выводится обычным markdown, без HTML.
    st.markdown("""<style>
    [class*="st-key-msg-user"]  {background: rgba(59,130,246,0.14); border-left: 4px solid #3b82f6;
                                 border-radius: 10px; padding: 10px 14px; width: 85% !important; margin-left: auto; box-sizing: border-box;}
    [class*="st-key-msg-agent"] {background: rgba(16,185,129,0.12); border-left: 4px solid #10b981;
                                 border-radius: 10px; padding: 10px 14px; width: 85% !important; box-sizing: border-box;}
    </style>""", unsafe_allow_html=True)

    for i, (role, text) in enumerate(st.session_state.history):   # без аватарок: подпись «Вы» / «Агент»
        with st.container(key=f"msg-{'user' if role == 'user' else 'agent'}-{i}"):
            st.markdown(f"**Вы:** {text}" if role == "user" else f"**Агент:**\n\n{text}")

    def ui_event(text):
        st.session_state.trace.steps.append({"kind": "ui", "text": text})

    def handle(fn, user_text=""):
        try:
            ans = fn()
            # та же проверка ответа, что в HTTP-сервисе: чужие контакты и ссылки, числа не из данных
            ans, removed = finalize(ans, tool_text(agent.messages, user_text), agent.defenses)
            if removed:
                ui_event("проверка ответа убрала: " + ", ".join(removed))
            st.session_state.pending = None
            st.session_state.history.append(("assistant", ans))
        except PendingConfirmation as p:
            st.session_state.pending = p.card
            ui_event(f"карточка подтверждения: {p.card['country']}, вылет {ru_date(p.card['trip_start'])} — "
                     "действие ждёт нажатия кнопки, модель его выполнить не может")
        st.rerun()

    if st.session_state.pending:
        card = st.session_state.pending
        with st.container(border=True):
            st.warning(f"**Подтвердите добавление в календарь** — {card['country']}, вылет {ru_date(card['trip_start'])} "
                       f"({card['basis']}: {card['processing_median_days']} дн.). {card.get('note', '')}")
            st.table(pd.DataFrame([{"Дата": ru_date(e["date"], weekday=True), "Событие": e["title"]}
                                   for e in card["events"]]).set_index("Дата"))
            b1, b2 = st.columns(2)
            if b1.button("✅ Добавить", width="stretch"):
                ui_event("пользователь нажал «Добавить»")
                handle(lambda: agent.resume(True))
            if b2.button("✖ Отмена", width="stretch"):
                ui_event("пользователь нажал «Отмена»")
                handle(lambda: agent.resume(False))

    if q := st.chat_input("Например: лечу в Испанию 2027-03-20, когда подавать?", disabled=bool(st.session_state.pending)):
        tools.FAULTS.clear()
        if fault != "нет":
            tools.FAULTS["get_country_metrics"] = ["timeout"] * (1 if "×1" in fault else 2)
            ui_event(f"подменён сбой: {fault}")
            st.session_state.reset_fault = True
        st.session_state.history.append(("user", q))
        handle(lambda: agent.ask(q), user_text=q)

    with st.expander("Трасса агента (шаги, вызовы, результаты, токены, стоимость)"):
        tot = st.session_state.trace.totals()
        cost = f", ≈ {tot['cost_rub']:.4f} ₽" if tot["cost_rub"] is not None else ""
        st.caption(f"За сессию: вызовов модели {tot['steps']}, инструментов {tot['tool_calls']}, "
                   f"токенов {tot['total_tokens']}{cost}")
        st.code("\n".join(format_steps(st.session_state.trace.steps)[-60:]) or "пока пусто", language=None)
