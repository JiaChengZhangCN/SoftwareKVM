# -*- coding: utf-8 -*-
"""配置模板、密钥生成与加载。

密钥不写死默认值：首次运行随机生成并写回配置，副机填同一个即可。
"""
from __future__ import annotations

import json
import os
import secrets

from .logutil import log
from .paths import HERE


LEGACY_DEFAULT_SECRET = "wb-kvm-2026"

TEMPLATES = {
    "server": {
        "role": "server", "port": 9999, "secret": "",
        "peer_side": "right", "sensitivity": 1.0,
        "peer_width": 0, "peer_height": 0,
        "hide_local_cursor": True,
        # 屏幕标定（纵向对齐）：stretch=顶→顶、底→底按比例对齐（默认，
        # 两块屏高不同也不会「最下面切不过去/一切过去就跳一截」）；
        # 也可填 center / top / bottom（1:1，不缩放，分别居中/顶对齐/底对齐）
        "vertical_align": "stretch",
        # 切屏防误触（参考 Deskflow 的 dead corners / switchDelay）
        # 角落死区：出口边上下两端各 N 像素内不切屏，避免点关闭按钮时跳屏；0=关
        "switch_lock_margin": 48,
        # 锁哪些角：auto=出口边那一侧的上下角 / "none" / "top-left,bottom-right"
        "switch_lock_corners": "auto",
        # 必须在边缘停留多少毫秒才真的切屏；0=碰边即切（退回安全区会立刻撤销）
        "switch_delay_ms": 0,
        # 副屏与主屏同速：按本机 Windows 指针弹道（鼠标档位 + 提高指针精确度曲线）
        # 复刻加速后再发给副屏。false = 副屏按 raw 1:1 走（快速甩动时会比主屏慢）
        "match_system_accel": True,
    },
    "client": {
        "role": "client", "server_ip": "192.168.1.100",
        "port": 9999, "secret": "",
        # "auto"=自适应播放延迟（默认，最顺）/ 数字=固定毫秒 / false=逐帧直通（延迟最低）
        # 有线链路可以把两项都关掉：kvm.exe wired on（见 README「有线链路」）
        "motion_pacing": "auto",
        # 轨迹预测：用卡尔曼把「缓冲造成的一帧滞后」用速度外推补回来。
        # "auto"=跟着播放延迟走（默认，补偿上限 8px、停顿 30ms 内平滑退回）
        # 数字=固定补偿毫秒 / false=关（最保守）
        "motion_predict": "auto",
        # 不被主机控制时隐藏副机本机指针（副机自己接了鼠标/触摸板要单独用时设 false）
        "hide_cursor_when_idle": True,
    },
}


def _new_secret() -> str:
    """随机生成连接密钥，避免把固定默认密钥写进公开仓库。"""
    return secrets.token_hex(8)


def _ensure_secret(cfg: dict, path: str) -> None:
    """缺少密钥、或仍是旧版固定默认密钥时，生成随机密钥并写回配置。"""
    cur = str(cfg.get("secret") or "").strip()
    if cur and cur != LEGACY_DEFAULT_SECRET:
        return
    cfg["secret"] = _new_secret()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        log(f"已生成随机连接密钥: {cfg['secret']}")
        log("副机安装时请填写同一密钥，否则无法连接")
    except OSError as e:
        log(f"密钥写回配置失败: {e}（仅本次运行生效）")


def _default_cfg(role: str) -> str:
    return os.path.join(HERE, f"config_{role}.json")


def _load_cfg(role: str, path: str) -> dict:
    if not os.path.exists(path):
        tpl = TEMPLATES[role]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(tpl, f, ensure_ascii=False, indent=2)
        log(f"已生成默认配置: {path}")
        if role == "client":
            log("请先修改其中的 server_ip 为主机 IP，再重新启动客户端")
    with open(path, "r", encoding="utf-8") as f:
        cfg = json.load(f)
    # 老配置没有 role 字段：补上，之后托盘才能无参启动
    if not str(cfg.get("role", "")).strip() in ("server", "client"):
        cfg["role"] = _role_from_cfg(cfg, role)
        try:
            with open(path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
        except OSError:
            pass
    _ensure_secret(cfg, path)
    return cfg


def _role_from_cfg(cfg: dict, fallback: str = "server") -> str:
    r = str(cfg.get("role", "")).lower()
    if r in ("server", "client"):
        return r
    m = str(cfg.get("mode", "")).lower()
    if m in ("server", "client"):
        return m
    return "client" if str(cfg.get("server_ip", "")).strip() else fallback


def _peek_role(path: str) -> str | None:
    """配置已存在时先探出角色，避免把副机配置误当主机模板。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return _role_from_cfg(json.load(f))
    except Exception:
        return None
