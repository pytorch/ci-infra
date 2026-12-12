"""Unit tests for the gateway's registrations: which task holds a pod IP, and its grant."""

import gateway_registry
import gateway_registry as registry
from gateway_registry import Registration, Registry, ServiceGrant

GRANT = {"github": ServiceGrant(("pytorch/pytorch",), ("issues",))}


def reg(task_id="aaaaaaaaaaaa", pod_ip="2600:1f18::5", expires_at=2_000_000_000, services=None):
    return Registration(task_id, pod_ip, GRANT if services is None else services, expires_at)


def test_addresses_match_in_any_written_form():
    r = Registry()
    r.put(reg(pod_ip="2600:1f18:0:0::5"))
    r.put(reg(task_id="bbbbbbbbbbbb", pod_ip="10.0.0.5"))
    assert r.lookup("2600:1f18::5", now=0).task_id == "aaaaaaaaaaaa"
    assert r.lookup("2600:1F18:0000::0005", now=0).task_id == "aaaaaaaaaaaa"
    assert r.lookup("::ffff:10.0.0.5", now=0).task_id == "bbbbbbbbbbbb"
    assert r.lookup("10.0.0.5", now=0).task_id == "bbbbbbbbbbbb"
    assert r.lookup("2600:1f18::6", now=0) is None
    assert r.lookup("not an address", now=0) is None


def test_an_expired_registration_is_gone():
    r = Registry()
    r.put(reg(expires_at=100))
    assert r.lookup("2600:1f18::5", now=99) is not None
    assert r.lookup("2600:1f18::5", now=100) is None
    r.remove("aaaaaaaaaaaa")  # already pruned: not an error


def test_remove_forgets_the_task():
    r = Registry()
    r.put(reg())
    r.remove("aaaaaaaaaaaa")
    assert r.lookup("2600:1f18::5", now=0) is None
    r.remove("aaaaaaaaaaaa")


def test_the_latest_task_on_an_address_wins():
    """A pod IP reused after a task whose removal failed belongs to the new task."""
    r = Registry()
    r.put(reg(task_id="aaaaaaaaaaaa"))
    r.put(reg(task_id="bbbbbbbbbbbb"))
    assert r.lookup("2600:1f18::5", now=0).task_id == "bbbbbbbbbbbb"
    r.remove("aaaaaaaaaaaa")  # the old task's late removal does not drop the new one
    assert r.lookup("2600:1f18::5", now=0).task_id == "bbbbbbbbbbbb"


def test_reregistration_keeps_the_call_count():
    r = Registry()
    r.put(reg(expires_at=100))
    first = r.lookup("2600:1f18::5", now=0)
    assert r.count_call(first, cap=5)
    assert r.count_call(first, cap=5)
    r.put(reg(expires_at=200))
    again = r.lookup("2600:1f18::5", now=150)
    assert again.calls == 2
    assert again.expires_at == 200


def test_the_call_past_the_cap_is_refused():
    r = Registry()
    r.put(reg())
    held = r.lookup("2600:1f18::5", now=0)
    assert [r.count_call(held, cap=2) for _ in range(3)] == [True, True, False]


def test_normalise():
    assert gateway_registry.normalise("::ffff:10.1.2.3") == "10.1.2.3"
    assert gateway_registry.normalise("2600:1F18::0001") == "2600:1f18::1"
    assert gateway_registry.normalise("fe80::1%eth0") == "fe80::1"


def test_a_removed_task_cannot_be_registered_again():
    """A re-send still in flight when the task is removed must not bring it back."""
    r = Registry()
    r.put(reg(expires_at=200), now=0)
    r.remove("aaaaaaaaaaaa", now=10)
    assert r.put(reg(expires_at=200), now=20) is False
    assert r.lookup("2600:1f18::5", now=30) is None


def test_a_task_removed_before_it_registered_stays_removed():
    r = Registry()
    r.remove("aaaaaaaaaaaa", now=0)
    assert r.put(reg(), now=registry.REMOVED_FOR_S - 1) is False
    assert r.put(reg(), now=registry.REMOVED_FOR_S + 1) is True


def test_the_removal_is_forgotten_after_the_task_expires():
    r = Registry()
    r.put(reg(expires_at=200), now=0)
    r.remove("aaaaaaaaaaaa", now=10)
    r.lookup("::1", now=201)  # prunes the removal with the expiry
    assert r.put(reg(expires_at=400), now=202) is True
