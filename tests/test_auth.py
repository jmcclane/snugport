import pytest

from snugport.providers.base import LoginFailed


def test_first_check_without_session_alerts_once(env):
    assert env.auth.check() == "needs_password"
    assert env.events() == ["auth_required"]
    env.auth.check()  # same state again: throttled, no spam
    assert env.events() == ["auth_required"]


def test_login_flow_and_restore_notification(env):
    env.auth.check()
    assert env.auth.login("demo") == "needs_2fa"
    assert env.auth.submit_2fa("123 456") == "ok"
    assert env.events() == ["auth_required", "auth_required", "auth_restored"]
    assert env.auth.snapshot()["days_left"] == 60


def test_wrong_password_and_code(env):
    with pytest.raises(LoginFailed):
        env.auth.login("nope")
    env.auth.login("demo")
    with pytest.raises(LoginFailed):
        env.auth.submit_2fa("000000")
    with pytest.raises(LoginFailed):
        env.auth.submit_2fa("12")
    assert env.auth.current == "needs_2fa"


def test_expiry_is_detected_and_reminded(env):
    env.sign_in()
    env.provider.expire()
    assert env.auth.check() == "needs_2fa"
    assert env.events() == ["auth_required"]
    env.clock.advance(hours=23)
    env.auth.check()
    assert env.events() == ["auth_required"]  # reminder not due yet
    env.clock.advance(hours=2)
    env.auth.check()
    assert env.events() == ["auth_required", "auth_required"]


def test_no_automatic_login_retries_while_waiting_for_code(env):
    env.sign_in()
    env.provider.expire()
    calls = []
    original = env.provider.login
    env.provider.login = lambda pw, fresh=False: (calls.append(pw), original(pw, fresh))[1]
    for _ in range(5):
        env.auth.check()
    assert len(calls) == 1  # one silent renewal attempt, then wait for the user


def test_no_login_retries_when_apple_forgets_the_pending_challenge(env):
    """Real iCloud reports a half-finished login simply as 'signed out'."""
    from snugport.providers.base import AuthStatus

    env.sign_in()
    env.provider.expire()
    assert env.auth.check() == "needs_2fa"  # one silent attempt, Apple wants a code
    env.provider.probe = lambda: AuthStatus()
    calls = []
    original = env.provider.login
    env.provider.login = lambda pw, fresh=False: (calls.append(pw), original(pw, fresh))[1]
    for _ in range(5):
        env.clock.advance(hours=1)
        assert env.auth.check() == "needs_2fa"
    assert calls == [], "every further attempt would push a new code to the user's devices"
    assert env.auth.submit_2fa("123456") == "ok"  # the pending code still works


def test_early_warning_before_expected_expiry(env):
    env.sign_in()
    env.clock.advance(days=52)
    assert env.auth.check() == "ok"
    env.clock.advance(days=2)  # 54 days old, 6 left, warn threshold 7
    assert env.auth.check() == "expiring_soon"
    assert env.events() == ["auth_expiring"]
    assert env.auth.usable
    # renewing resets the clock and the warning
    env.auth.login("demo")
    assert env.auth.submit_2fa("123456") == "ok"
    assert env.auth.snapshot()["days_left"] == 60


def test_network_blips_do_not_alarm_but_outage_does(env):
    env.sign_in()
    env.provider.unreachable = True
    assert env.auth.check() == "ok"
    assert env.auth.check() == "ok"
    assert env.events() == []
    assert env.auth.check() == "error"
    assert env.events() == ["auth_error"]
    env.provider.unreachable = False
    assert env.auth.check() == "ok"
    assert env.events() == ["auth_error", "auth_restored"]


def test_password_is_never_persisted(env):
    env.sign_in()
    assert "'demo'" not in "\n".join(env.state._db.iterdump())


# --- renewal, learned lifetime, busy accounts ------------------------------------
def test_deliberate_renewal_is_not_an_alarm(env):
    env.sign_in()
    env.clock.advance(days=40)
    calls = []
    original = env.provider.login
    env.provider.login = lambda pw, fresh=False: (calls.append(fresh), original(pw, fresh))[1]
    assert env.auth.login() == "needs_2fa"  # password still in memory
    assert calls == [True], "a healthy account must be renewed with a fresh session"
    assert env.auth.submit_2fa("123456") == "ok"
    assert env.events() == []  # neither 'required' nor 'restored'
    assert env.auth.snapshot()["days_left"] == 60
    assert env.auth.row["observed_lifetime_days"] is None  # a renewal says nothing about the real lifetime


def test_login_on_expired_account_is_not_fresh(env):
    env.auth.check()
    calls = []
    original = env.provider.login
    env.provider.login = lambda pw, fresh=False: (calls.append(fresh), original(pw, fresh))[1]
    env.auth.login("demo")
    assert calls == [False]


def test_observed_lifetime_sharpens_the_next_warning(env):
    env.sign_in()
    env.clock.advance(days=31)
    env.provider.expire()
    assert env.auth.check() == "needs_2fa"
    assert env.auth.row["observed_lifetime_days"] == 31
    assert "31 Tage" in env.sent[-1]["message"]
    env.auth.submit_2fa("123456")
    snap = env.auth.snapshot()
    assert (snap["lifetime_days"], snap["lifetime_observed"], snap["days_left"]) == (31, True, 31)
    env.sent.clear()
    env.clock.advance(days=23)
    assert env.auth.check() == "ok"
    env.clock.advance(days=2)  # day 25 of 31, 6 left
    assert env.auth.check() == "expiring_soon"
    assert env.events() == ["auth_expiring"]


def test_very_short_sessions_are_not_learned(env):
    env.sign_in()
    env.clock.advance(days=2)
    env.provider.expire()
    env.auth.check()
    assert env.auth.row["observed_lifetime_days"] is None


def test_silent_renewal_with_password_when_device_trust_is_still_valid(env):
    env.sign_in()
    env.provider.expire()
    env.provider.trust_valid = True
    assert env.auth.check() == "ok"
    assert env.events() == []


def test_dashboard_action_does_not_hang_while_a_job_uses_the_account(env):
    import threading

    from snugport.providers.base import AccountBusy

    env.sign_in()
    env.auth.busy_timeout = 0.05
    holding, release = threading.Event(), threading.Event()

    def job():
        with env.auth.lock:
            holding.set()
            release.wait(5)

    t = threading.Thread(target=job)
    t.start()
    holding.wait(5)
    try:
        for action in (env.auth.check, env.auth.login, lambda: env.auth.submit_2fa("123456")):
            with pytest.raises(AccountBusy):
                action()
    finally:
        release.set()
        t.join()
    assert env.auth.check() == "ok"


def test_reason_for_a_rejected_session_is_shown(env):
    from snugport.providers.base import AuthStatus

    env.sign_in()
    env.auth._password = None
    env.provider.probe = lambda: AuthStatus(True, False, True, "Apple bestätigt das Gerät nicht mehr als vertrauenswürdig.")
    assert env.auth.check() == "needs_2fa"
    assert "nicht mehr als vertrauenswürdig" in env.auth.snapshot()["detail"]
    assert "nicht mehr als vertrauenswürdig" in env.sent[-1]["message"]


def test_a_failed_sign_in_stays_visible_until_one_works(env):
    """The dashboard shows the answer to a click for seconds; what Apple said must not be gone after that."""
    from snugport.providers.base import ProviderError

    def apple_says_no(password, fresh=False):
        raise ProviderError("PyiCloudAPIResponseException: <html><body><h1>Service Unavailable</h1>" + "x " * 4000 + "</body></html>")

    working = env.provider.login
    env.provider.login = apple_says_no
    with pytest.raises(ProviderError):
        env.auth.login("demo")
    snap = env.auth.snapshot()
    assert snap["login_error"].startswith("PyiCloudAPIResponseException: Service Unavailable")
    assert len(snap["login_error"]) <= 300 and "<" not in snap["login_error"] and snap["login_error_at"]
    assert any(e["message"].startswith("Anmeldung fehlgeschlagen: PyiCloudAPIResponseException") for e in env.state.events())

    env.provider.login = working
    with pytest.raises(LoginFailed):
        env.auth.login("nope")
    assert env.auth.snapshot()["login_error"] == "wrong password"
    env.auth.login("demo")  # password accepted, code still wanted: the old error no longer applies
    assert env.auth.snapshot()["login_error"] == ""
    with pytest.raises(LoginFailed):
        env.auth.submit_2fa("000000")
    assert env.auth.snapshot()["login_error"] == "wrong verification code"
    env.auth.submit_2fa("123456")
    assert env.auth.snapshot()["login_error"] == "" and env.auth.snapshot()["login_error_at"] is None


def test_a_mistyped_code_is_not_kept_as_a_sign_in_error(env):
    env.auth.login("demo")
    with pytest.raises(LoginFailed):
        env.auth.submit_2fa("12")  # Snugport's own check, Apple was not asked
    assert env.auth.snapshot()["login_error"] == ""
