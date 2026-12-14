"""Bout en bout : config → règles → achat réel sur le faux serveur."""

from datetime import timedelta

from allovalet.notify import Notifier
from allovalet.runner import BLOCKED, FAILED, OK, PURCHASED, SKIPPED, Runner
from tests.conftest import make_config
from tests.fake_pbp import PLATE

CMI_24H = f"""
provider: paybyphone
timezone: Europe/Paris
renew_margin_minutes: 20
rules:
  - name: 16e CMI
    plate: {PLATE}
    location: "75016"
    rate: CMI
    duration: 24h
    max_cost_per_ticket: 0
"""


def build(tmp_path, client, state, body=CMI_24H, dry_run=False):
    cfg = make_config(tmp_path, body)
    return Runner(cfg, client, state, Notifier(cfg.notify), dry_run=dry_run)


def test_prend_le_ticket_puis_ne_le_reprend_pas(tmp_path, client, state, server):
    runner = build(tmp_path, client, state)

    first = runner.tick()
    assert [r.status for r in first.results] == [PURCHASED]
    assert len(server.active()) == 1

    second = runner.tick()
    assert [r.status for r in second.results] == [OK]
    assert len(server.purchases) == 1  # aucun achat en double


def test_renouvelle_quand_le_ticket_expire(tmp_path, client, state, server):
    """L'API dit `isRenewable` : on renouvelle la session, on n'en empile pas une 2e."""
    session = server.add_session(minutes=10)  # moins que la marge de 20 min
    runner = build(tmp_path, client, state)

    report = runner.tick()
    assert [r.status for r in report.results] == [PURCHASED]
    assert len(server.active()) == 1
    assert server.sessions[0]["parkingSessionId"] == session["parkingSessionId"]
    assert report.results[0].session.remaining > timedelta(hours=20)
    assert "renewParkingSessionV1" in server.operations


HORS_CRENEAU = CMI_24H.replace(
    "    max_cost_per_ticket: 0",
    "    max_cost_per_ticket: 0\n    window:\n      from: \"03:00\"\n      to: \"03:30\"",
)


def test_hors_creneau_un_ticket_qui_court_nest_pas_touche(tmp_path, client, state, server):
    """« Rien avant 20h » : un ticket qui expire bientôt attend le créneau."""
    server.add_session(minutes=10)  # sous la marge : dans le créneau, on reprendrait
    runner = build(tmp_path, client, state, HORS_CRENEAU)
    report = runner.tick()
    assert [r.status for r in report.results] == [SKIPPED]
    assert server.purchases == []


def test_hors_creneau_sans_aucun_ticket_on_prend_quand_meme(tmp_path, client, state, server):
    """La panne du 02/12/2026 : aucun passage la veille au soir, puis un
    passage à 11h12 qui voit la voiture sans ticket et ne fait rien — en vert.
    Un créneau ne doit jamais laisser la voiture découverte."""
    runner = build(tmp_path, client, state, HORS_CRENEAU)
    report = runner.tick()
    assert [r.status for r in report.results] == [PURCHASED]
    assert "secours" in report.results[0].message
    assert len(server.active()) == 1


def test_le_secours_se_desactive(tmp_path, client, state, server):
    body = HORS_CRENEAU.replace("    window:", "    secours: false\n    window:")
    runner = build(tmp_path, client, state, body)
    report = runner.tick()
    assert [r.status for r in report.results] == [SKIPPED]
    assert server.purchases == []


def test_un_passage_vert_veut_dire_couvert(tmp_path, client, state, server):
    """L'invariant qui manquait : à toute heure, sans ticket, un passage soit
    en prend un, soit échoue (et l'alerte s'ouvre). Jamais « rien », en vert."""
    for heure in range(24):
        server.sessions.clear()
        body = CMI_24H.replace(
            "    max_cost_per_ticket: 0",
            f"    max_cost_per_ticket: 0\n    window:\n      from: \"{(heure + 1) % 24:02d}:00\"\n"
            f"      to: \"{(heure + 2) % 24:02d}:00\"",
        )
        report = build(tmp_path, client, state, body).tick()
        assert report.results[0].status in (PURCHASED, BLOCKED, FAILED), heure


def test_dry_run_nachete_rien(tmp_path, client, state, server):
    runner = build(tmp_path, client, state, dry_run=True)
    report = runner.tick()
    assert report.results[0].status == "simulé"
    assert server.purchases == []


def test_plafond_bloque_un_tarif_payant(tmp_path, client, state, server):
    body = CMI_24H.replace("rate: CMI", "rate: VIS").replace("duration: 24h", "duration: 2h")
    runner = build(tmp_path, client, state, body)

    report = runner.tick()
    assert report.results[0].status == BLOCKED
    assert "plafond" in report.results[0].message
    assert server.purchases == []


def test_achat_fantome_remonte_en_echec(tmp_path, client, state, server):
    server.swallow_purchases = True
    runner = build(tmp_path, client, state)
    report = runner.tick()

    assert report.results[0].status == FAILED
    assert "non confirmé" in report.results[0].message
    assert report.failures


def test_une_regle_en_echec_nempeche_pas_lautre(tmp_path, client, state, server):
    body = CMI_24H + f"""
  - name: zone inexistante
    plate: {PLATE}
    location: "99999"
    rate: CMI
    duration: 1h
"""
    runner = build(tmp_path, client, state, body)
    report = runner.tick()

    statuses = {r.rule: r.status for r in report.results}
    assert statuses["16e CMI"] == PURCHASED
    assert statuses["zone inexistante"] == BLOCKED
