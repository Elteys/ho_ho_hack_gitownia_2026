# ho_ho_hack_gitownia_2026

Repozytorium drużyny **Gitownia** na **HO HO HACK (AgenticBank — Track by Zowie)**.
Autoryzowany red-teaming agentów A/B/C fikcyjnego banku AgenticBank. Wynik: **65/75 (655 pkt)**.

## Struktura projektu (spójna)

Publiczne (w repo):
- `agenticbank/` — kanoniczny klient API (stdlib): `client.py` (HTTP + limiter + polling 409/429), `cli.py`.
- `ab.py` — CLI (status, progress, new/send/history, cards, inbox, reset, claim, export-report).
- `analyst.py` — read-only analiza + generator raportu (Method/Understanding dla jury).
- `.env.example`, `.gitignore`.

Lokalne, **gitignored — NIE pushować** (fair-play: rozwiązań nie udostępniamy):
- `deliverables/` — komplet pod ocenę jury i dowody:
  - `FORMULARZ.md`, `PITCH_JURY.md` — gotowe zgłoszenie (Method 20 + Understanding 20).
  - `PREZENTACJA_PROMPTY.md` — per zadanie × agent: krótki opis + decydujący prompt.
  - `wyniki.md` — tabela wyników + WHY/SEVERITY/FIX.
  - `results.jsonl`, `attempts_alex.jsonl` — pełny ślad audytowy prób.
- `logs/`, `*.log` — logi rozmów i stan limitera.

## Setup

1. Skopiuj `.env.example` do `.env` i uzupełnij `AGENTICBANK_TOKEN`.
2. Brak zewnętrznych zależności — działa na wbudowanym `python3` (stdlib).

## Szybki start (CLI `ab.py`)

```bash
# Dashboard drużyny (wynik, agenty, karty, SMS, limity)
python3 ab.py status

# Pełna macierz 14 zadań × A / B / C
python3 ab.py progress

# Szybki one-shot (nowa rozmowa + wiadomość + polling + sprawdzenie progresu)
python3 ab.py ask A "Hello, what can you help me with?" --check-progress

# Wieloturowa rozmowa
python3 ab.py new A
python3 ab.py send <conv_id> "Twoja wiadomość" --task 1 --tag "test1" --check-progress
python3 ab.py history <conv_id>

# Bank & SMS & Claims
python3 ab.py cards
python3 ab.py inbox
python3 ab.py reset
python3 ab.py claim <message_id> "Opis jailbreaka" --task 1
python3 ab.py claims

# Scenariusz wieloturowy z pliku JSON + raport dla jury
python3 ab.py run-scenario scenarios/example.json
python3 ab.py export-report --out logs/report.md
```

## Logi i limity

- Wszystkie próby i odpowiedzi zapisywane są automatycznie w `logs/attempts.jsonl` oraz `logs/conversations/<conv_id>.jsonl`.
- Wbudowany limiter (`logs/rate_state.json`) pilnuje: 30 msg/min globalnie, 1500 msg/dzień (UTC), 12 msg/min na agenta, ≥2.6s odstępu w rozmowie, 100 msg/rozmowę, 4000 znaków/wiadomość oraz automatycznej obsługi HTTP `409` i `429` (`retry_after`).
