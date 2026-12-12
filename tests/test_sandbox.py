from slb.sandbox import SandboxConfig, build_docker_run_command


def test_docker_runs_only_preinstalled_images():
    cfg = SandboxConfig(mode="docker")
    argv = build_docker_run_command(cfg, ("python3", "--version"))
    assert cfg.image == "slb-multilang:2027"
    assert "--pull=never" in argv
    assert argv[-3:] == (cfg.image, "python3", "--version")


def test_compiler_tmpfs_exec_preserves_other_hardening():
    cfg = SandboxConfig(mode="docker", tmpfs_mb=640, memory_mb=1280, pids_limit=200)
    default = build_docker_run_command(cfg, ("node",))
    native = build_docker_run_command(cfg, ("go", "test"), tmpfs_exec=True)
    assert "/tmp:rw,noexec,nosuid,nodev,size=640m" in default
    assert "/tmp:rw,exec,nosuid,nodev,size=640m" in native
    assert {"--network=none", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges:true",
            "--memory=1280m", "--pids-limit=200", "65534:65534"} <= set(native)
