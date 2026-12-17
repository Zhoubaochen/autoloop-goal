"""工程探测：一个 git 根下面多个独立工程（Maven / Node），以及 aggregator 剪枝。"""

from __future__ import annotations

import pathlib

from autoloop.factory import workspaces


def _write(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _pom(group: str, artifact: str, deps: list[str] | None = None,
         modules: list[str] | None = None, packaging: str = "jar",
         boot: bool = False) -> str:
    dep_xml = "".join(
        f"<dependency><groupId>{d.split(':')[0]}</groupId>"
        f"<artifactId>{d.split(':')[1]}</artifactId>"
        f"<version>1.0.0-SNAPSHOT</version></dependency>" for d in (deps or []))
    mod_xml = "".join(f"<module>{m}</module>" for m in (modules or []))
    plugin = ("<build><plugins><plugin><groupId>org.springframework.boot</groupId>"
              "<artifactId>spring-boot-maven-plugin</artifactId></plugin></plugins></build>"
              if boot else "")
    return (f"<project xmlns='http://maven.apache.org/POM/4.0.0'>"
            f"<modelVersion>4.0.0</modelVersion><groupId>{group}</groupId>"
            f"<artifactId>{artifact}</artifactId><version>1.0.0-SNAPSHOT</version>"
            f"<packaging>{packaging}</packaging>"
            f"{'<modules>' + mod_xml + '</modules>' if mod_xml else ''}"
            f"<dependencies>{dep_xml}</dependencies>{plugin}</project>")


def test_detects_independent_projects_under_code_dir(tmp_path: pathlib.Path):
    """就是线上那种结构：.git 旁边一个 code/，里面几个没有 parent 的工程。"""
    repo = tmp_path / "repo"
    _write(repo / "code/common/pom.xml", _pom("demo", "common"))
    _write(repo / "code/svc-order/pom.xml", _pom("demo", "svc-order", ["demo:common"]))
    _write(repo / "code/svc-order/src/main/java/demo/order/App.java",
           "package demo.order;\npublic class App { public static void main(String[] a) {} }\n")
    _write(repo / "code/svc-user/pom.xml", _pom("demo", "svc-user", ["demo:common"], boot=True))

    got = workspaces.detect(str(repo))
    by_path = {w["path"]: w for w in got["workspaces"]}

    assert set(by_path) == {"code/common", "code/svc-order", "code/svc-user"}
    assert by_path["code/common"]["kind"] == "lib"
    assert by_path["code/svc-order"]["kind"] == "service"
    assert "exec:java" in by_path["code/svc-order"]["runCmd"]
    assert "exec.mainClass=demo.order.App" in by_path["code/svc-order"]["runCmd"]
    assert "spring-boot:run" in by_path["code/svc-user"]["runCmd"]
    assert by_path["code/svc-order"]["dependsOn"] == ["code/common"]
    # 被依赖的排前面
    assert got["order"].index("code/common") < got["order"].index("code/svc-order")


def test_aggregator_modules_are_not_listed_twice(tmp_path: pathlib.Path):
    repo = tmp_path / "repo"
    _write(repo / "pom.xml", _pom("demo", "parent", modules=["a", "b"], packaging="pom"))
    _write(repo / "a/pom.xml", _pom("demo", "a"))
    _write(repo / "b/pom.xml", _pom("demo", "b"))

    got = workspaces.detect(str(repo))
    paths = {w["path"] for w in got["workspaces"]}
    assert "a" not in paths and "b" not in paths
    assert "" in paths or "." in paths


def test_gate_checks_install_libraries_first(tmp_path: pathlib.Path):
    """服务工程的门禁前面必须有一条「先把库装上」，否则跨工程 SNAPSHOT 找不到。"""
    repo = tmp_path / "repo"
    _write(repo / "code/common/pom.xml", _pom("demo", "common"))
    _write(repo / "code/svc-order/pom.xml", _pom("demo", "svc-order", ["demo:common"]))
    got = workspaces.detect(str(repo))
    checks = workspaces.checks_for(got["workspaces"])
    cmds = [c["cmd"] for c in checks]
    assert any("install" in c and "common" in c for c in cmds)
    assert cmds.index(next(c for c in cmds if "install" in c)) < cmds.index(
        next(c for c in cmds if "svc-order" in c and "install" not in c))


def test_node_project_gets_scripts_run(tmp_path: pathlib.Path):
    repo = tmp_path / "repo"
    _write(repo / "apps/web/package.json",
           '{"name":"web","scripts":{"dev":"vite","build":"vite build"}}')
    got = workspaces.detect(str(repo))
    web = got["workspaces"][0]
    assert web["runCmd"] == "npm --prefix apps/web run dev"
    assert web["checks"][0]["cmd"] == "npm --prefix apps/web run build"


def test_missing_repo_is_reported_not_raised(tmp_path: pathlib.Path):
    got = workspaces.detect(str(tmp_path / "nope"))
    assert got["workspaces"] == [] and got["notes"]


def test_skips_target_and_node_modules(tmp_path: pathlib.Path):
    repo = tmp_path / "repo"
    _write(repo / "code/a/pom.xml", _pom("demo", "a"))
    _write(repo / "code/a/target/generated/pom.xml", _pom("demo", "junk"))
    _write(repo / "code/a/node_modules/x/pom.xml", _pom("demo", "junk2"))
    got = workspaces.detect(str(repo))
    assert [w["path"] for w in got["workspaces"]] == ["code/a"]


def test_ref_paths_normalised(tmp_path):
    from autoloop.factory.service import _normalise_refs
    assert _normalise_refs("docs/design, api/spec") == ["docs/design", "api/spec"]
    assert _normalise_refs(["/etc/passwd", "../x", "a/../../b", " ok/path ", "C:/win"]) == ["ok/path"]
    assert _normalise_refs(["a", "a", "b"]) == ["a", "b"]
    assert _normalise_refs(None) == []
    assert len(_normalise_refs([f"d{i}" for i in range(40)])) == 20
