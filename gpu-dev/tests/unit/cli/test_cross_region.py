"""list/show/edit find prod-east1 reservations when on prod (`reserve` routes H100 there)."""
from unittest.mock import MagicMock, patch

from rich.console import Console

from gpu_dev_cli import cli
from gpu_dev_cli.cli import main

UID = "alice@example.com"
EAST1_RID = "19baff3d-1111-2222-3333-444455556666"


def _config(environment="prod"):
    cfg = MagicMock(name="config")
    cfg.user_config = {"environment": environment}
    return cfg


def _conn():
    return {"reservation_id": EAST1_RID, "status": "active", "gpu_count": 1, "gpu_type": "h100",
            "pod_name": "gpu-dev-19baff3d", "ssh_command": "ssh dev@19baff3d.devservers.io"}


def _mgrs():
    """(prod_mgr, east1_mgr) for a reservation that only exists on east1."""
    prod, east1 = MagicMock(name="prod_mgr"), MagicMock(name="east1_mgr")
    prod.get_connection_info.return_value = None
    east1.get_connection_info.return_value = _conn()
    return prod, east1


def _invoke(cli_runner, args, prod, east1, *, fetched=(), picked=None):
    with patch("gpu_dev_cli.cli.console", Console(width=240, force_terminal=False)), \
         patch("gpu_dev_cli.cli.load_config", return_value=_config()), \
         patch("gpu_dev_cli.cli.authenticate_user", return_value={"user_id": UID}), \
         patch("gpu_dev_cli.cli.ReservationManager", return_value=prod), \
         patch("gpu_dev_cli.cli._east1_reservation_manager", return_value=east1), \
         patch("gpu_dev_cli.cli._fetch_reservations_cross_region", return_value=list(fetched)), \
         patch("gpu_dev_cli.cli.select_reservation_interactive", return_value=picked):
        return cli_runner.invoke(main, args)


def test_resolve_falls_back_to_east1():
    prod, east1 = _mgrs()
    with patch("gpu_dev_cli.cli._east1_reservation_manager", return_value=east1):
        assert cli._resolve_reservation(prod, _config(), "19baff3d", UID) == (east1, _conn())


def test_resolve_stays_on_current_cluster_when_found():
    prod, east1 = _mgrs()
    prod.get_connection_info.return_value = _conn()
    with patch("gpu_dev_cli.cli._east1_reservation_manager", return_value=east1) as e1:
        assert cli._resolve_reservation(prod, _config(), "19baff3d", UID) == (prod, _conn())
    e1.assert_not_called()


def test_resolve_only_falls_back_from_prod():
    prod, _ = _mgrs()
    with patch("gpu_dev_cli.cli._east1_reservation_manager") as e1:
        assert cli._resolve_reservation(prod, _config("staging"), "x", UID) == (prod, None)
    e1.assert_not_called()


def test_show_explicit_east1_id(cli_runner):
    prod, east1 = _mgrs()
    result = _invoke(cli_runner, ["show", "19baff3d"], prod, east1)
    assert result.exit_code == 0, result.output
    assert "Could not get connection info" not in result.output
    east1.get_connection_info.assert_called_once_with("19baff3d", UID)


def test_show_no_id_includes_east1(cli_runner):
    prod, east1 = _mgrs()
    fetched = [{"reservation_id": EAST1_RID, "status": "active", "_region": "us-east-1"}]
    result = _invoke(cli_runner, ["show"], prod, east1, fetched=fetched)
    assert result.exit_code == 0, result.output
    assert "No reservations found" not in result.output
    east1.get_connection_info.assert_called_once_with(EAST1_RID, UID)


def test_edit_extend_goes_to_east1(cli_runner):
    prod, east1 = _mgrs()
    east1.extend_reservation.return_value = True
    result = _invoke(cli_runner, ["edit", "19baff3d", "--extend", "2", "--no-interactive"],
                     prod, east1)
    assert result.exit_code == 0, result.output
    east1.extend_reservation.assert_called_once_with(EAST1_RID, UID, 2.0)
    prod.extend_reservation.assert_not_called()


def test_edit_picker_lists_east1(cli_runner):
    prod, east1 = _mgrs()
    east1.enable_jupyter.return_value = True
    fetched = [{"reservation_id": EAST1_RID, "status": "active", "_region": "us-east-1"}]
    result = _invoke(cli_runner, ["edit", "--enable-jupyter", "--interactive"], prod, east1,
                     fetched=fetched, picked=EAST1_RID)
    assert result.exit_code == 0, result.output
    assert "No active reservations found" not in result.output
    east1.enable_jupyter.assert_called_once_with(EAST1_RID, UID)


def test_list_reads_east1_with_configured_session(cli_runner):
    prod, east1 = _mgrs()
    prod.list_reservations.return_value = []
    cfg = _config()
    table = cfg.session.resource.return_value.Table.return_value
    table.query.return_value = {"Items": [{
        "reservation_id": EAST1_RID, "user_id": UID, "gpu_count": 1, "gpu_type": "h100",
        "status": "active", "created_at": "2026-12-07T10:00:00+00:00",
        "expires_at": "2099-01-01T00:00:00+00:00"}]}
    with patch("gpu_dev_cli.cli.console", Console(width=240, force_terminal=False)), \
         patch("gpu_dev_cli.cli.load_config", return_value=cfg), \
         patch("gpu_dev_cli.cli.authenticate_user", return_value={"user_id": UID}), \
         patch("gpu_dev_cli.cli.ReservationManager", return_value=prod):
        result = cli_runner.invoke(main, ["list"])
    assert result.exit_code == 0, result.output
    cfg.session.resource.assert_any_call("dynamodb", region_name="us-east-1")
    assert "19baff3d" in result.output
