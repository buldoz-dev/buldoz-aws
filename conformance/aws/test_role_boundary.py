"""aws.iam.Role ``PermissionsBoundary`` (buldoz-testinfra aws/bootstrap.cfn.yaml: the
nightly runner is bounded by the bootstrap's ceiling): set at create, changed,
drift reverted, left alone once removed from the program. Through conformance/fixtures/aws/boundary.py."""

from __future__ import annotations

from .conftest import botocore_client

PROGRAM = "boundary.py"


def kinds(result) -> dict[str, str]:
    return {a["address"]: a["kind"] for a in result["actions"]}


def boundary_of(role_name: str) -> str | None:
    role = botocore_client("iam").get_role(RoleName=role_name)["Role"]
    return (role.get("PermissionsBoundary") or {}).get("PermissionsBoundaryArn")


def test_boundary_set_changed_reverted_released(aws_engine):
    r = aws_engine.run_id
    run = lambda **kw: aws_engine.run(program=PROGRAM, **kw)  # noqa: E731
    try:
        created = run()
        assert created["status"] == "finished", created["message"]
        assert kinds(created) == {"b1": "create", "b2": "create", "runner": "create"}
        arns = {k: aws_engine.state()[k]["observed"]["PolicyArn"] for k in ("b1", "b2")}
        assert boundary_of(f"runner-{r}") == arns["b1"]
        assert aws_engine.state()["runner"]["observed"]["PermissionsBoundary"] == arns["b1"]
        assert run()["actions"] == []

        updated = run(case="update")
        assert updated["status"] == "finished", updated["message"]
        assert kinds(updated) == {"runner": "update"}
        assert boundary_of(f"runner-{r}") == arns["b2"]
        assert run(case="update")["actions"] == []

        # drift: the boundary removed out of band comes back (refresh=full reads the role)
        botocore_client("iam").delete_role_permissions_boundary(RoleName=f"runner-{r}")
        assert run(case="update", strict=True, refresh="full")["status"] == "strict"
        reverted = run(case="update", refresh="full")
        assert kinds(reverted) == {"runner": "revert"}, reverted
        assert boundary_of(f"runner-{r}") == arns["b2"]

        # Removed from the program: no default, so Buldoz stops managing it (08 § Diff:
        # a `record`), the boundary stays on the role.
        released = run(case="none")
        assert released["status"] == "finished", released["message"]
        assert kinds(released) == {"runner": "record"}
        assert boundary_of(f"runner-{r}") == arns["b2"]
        assert run(case="none")["actions"] == []
    finally:
        assert run(case="empty")["status"] == "finished"
    assert aws_engine.state() == {}
