from __future__ import annotations

import math
import os
import queue
import re
import threading
import traceback
from configparser import ConfigParser
from dataclasses import dataclass
from pathlib import Path
import tkinter as tk
from tkinter import filedialog, messagebox, ttk
from typing import Any

from maxwell2d_toolkit.initial_position import (
    INITIAL_POSITION_ABSOLUTE,
    INITIAL_POSITION_NORMALIZED,
    projectile_move_vector,
    projectile_move_reminder,
    validate_initial_position_mode,
)

SCRIPT_DIR = Path(__file__).resolve().parents[1]
_DEFAULT_SCR_HOLD_CURRENT = "1.5A"

try:
    from maxwell_circuit_toolkit.core import ensure_initial_position_variables, resolve_maxwell2d_design
    from maxwell_circuit_toolkit import (
        AcceleratorCircuitOptions,
        PROJECTILE_MOVE_VECTOR,
        PROJECTILE_MOVE_REMINDER,
        SCR_GATE_WIDTH_US,
        TOPOLOGY_FILM_CAPACITOR_SCR,
        TOPOLOGY_SINGLE_BOOST,
        available_topologies,
        build_accelerator_external_circuit,
        refresh_external_circuit_project_variables,
        topology_display_name,
    )
    TOOLKIT_IMPORT_ERROR = None
except Exception as exc:  # shown in GUI instead of crashing a .pyw silently
    AcceleratorCircuitOptions = None  # type: ignore[assignment]
    build_accelerator_external_circuit = None  # type: ignore[assignment]
    refresh_external_circuit_project_variables = None  # type: ignore[assignment]
    ensure_initial_position_variables = None  # type: ignore[assignment]
    PROJECTILE_MOVE_REMINDER = (
        "\u5728\u7ed8\u5236\u5b8c\u52a8\u5b50\u540e\uff0c\u6cbfZ+\u65b9\u5411\u6267\u884cMove\u64cd\u4f5c\uff0c"
        "Moving Vector\u4e3a(0,0,$proj_initZ)"
    )
    PROJECTILE_MOVE_VECTOR = "0,0,$proj_initZ"
    SCR_GATE_WIDTH_US = 100.0
    TOPOLOGY_FILM_CAPACITOR_SCR = "film_capacitor_scr"
    TOPOLOGY_SINGLE_BOOST = "single_boost"
    available_topologies = None  # type: ignore[assignment]
    topology_display_name = lambda key: str(key)  # type: ignore[assignment]
    TOOLKIT_IMPORT_ERROR = exc

@dataclass(frozen=True, slots=True)
class GUIConfig:
    project_path: Path
    maxwell_design: str
    circuit_design: str
    topology: str
    aedt_version: str | None
    non_graphical: bool
    delete_existing: bool
    switch_model_name: str
    diode_model_name: str
    diode_model_parameters: dict[str, str]
    ron: str
    roff: str
    von: str
    voff: str
    v1: str
    v2: str
    tr: str
    tf: str
    period: str
    vpwl_fall_delta: str
    vpwl_end_position: str
    pulse_shunt_resistance: str
    pos_on_prefix: str
    pos_dur_prefix: str
    coil_resistance_prefix: str
    capacitance_prefix: str
    esr_prefix: str
    initial_voltage_variable: str
    last_resistance_variable: str
    fallback_pos_on: str
    fallback_pos_dur: str
    first_stage_position_on: str
    fallback_capacitance: str
    fallback_initial_voltage: str
    fallback_esr: str
    fallback_last_resistance: str
    initial_position_mode: str = INITIAL_POSITION_ABSOLUTE
    coil_length_prefix: str = "coil_Len"
    scr_gate_width_us: float = SCR_GATE_WIDTH_US
    scr_freewheel: bool = True
    boost_use_scr: bool = False
    scr_hold_current: str = _DEFAULT_SCR_HOLD_CURRENT


def _release_aedt(app: Any, *, non_graphical: bool) -> None:
    """Release PyAEDT control; close only a headless session."""
    if app is None:
        return
    non_graphical = bool(non_graphical) and getattr(app, "_circuit_builder_owns_session", True)
    release = getattr(app, "release_desktop", None)
    if release is not None:
        try:
            release(close_projects=bool(non_graphical), close_desktop=bool(non_graphical))
            return
        except TypeError:
            try:
                release(bool(non_graphical), bool(non_graphical))
                return
            except Exception:
                pass
    desktop = getattr(app, "desktop_class", None)
    if desktop is not None:
        release = getattr(desktop, "release_desktop", None)
        if release is not None:
            try:
                release(close_projects=bool(non_graphical), close_desktop=bool(non_graphical))
                return
            except Exception:
                pass
    if non_graphical:
        close = getattr(getattr(app, "desktop_class", None), "close_desktop", None)
        if close is not None:
            close()


def _project_session(project_path: Path) -> tuple[int, int] | None:
    """Read the live owner of an AEDT project without changing its lock."""
    lock_path = Path(str(project_path) + ".lock")
    if not lock_path.is_file():
        return None
    lock_text = lock_path.read_text(encoding="utf-8", errors="replace")
    match = re.search(r"(?m)^\s*DesktopProcessID\s*=\s*(\d+)", lock_text)
    if match is None:
        return None
    from ansys.aedt.core.generic.general_methods import active_sessions

    process_id = int(match.group(1))
    sessions = active_sessions()
    if process_id not in sessions:
        return None
    return process_id, max(0, sessions[process_id])


def _find_open_project(desktop: Any, project_path: Path) -> Any:
    """Match by full file path so other projects and names cannot be confused."""
    for project in desktop.odesktop.GetProjects() or []:
        loaded_path = Path(project.GetPath()) / f"{project.GetName()}.aedt"
        if loaded_path.resolve() == project_path:
            return project
    return None


def _connect_maxwell2d(config: GUIConfig, progress, *, require_circuit: bool = False) -> Any:
    """Inspect the existing project before constructing a typed PyAEDT app."""
    from ansys.aedt.core import Desktop, Maxwell2d

    project_path = config.project_path.resolve()
    if not project_path.is_file():
        raise FileNotFoundError(f"AEDT 工程不存在：{project_path}")
    owner = _project_session(project_path)
    options = {
        "version": config.aedt_version,
        "non_graphical": config.non_graphical,
        "new_desktop": bool(config.non_graphical) and owner is None,
        "close_on_exit": False,
    }
    if owner is not None:
        options.update(aedt_process_id=owner[0], port=owner[1])
        progress("正在连接已打开目标工程的 AEDT 会话…")
    else:
        progress("正在连接 AEDT 并检查工程中的 Design 类型…")
    desktop = Desktop(**options)
    desktop._circuit_builder_owns_session = bool(config.non_graphical) and owner is None
    try:
        if owner is not None and desktop.aedt_process_id != owner[0]:
            raise RuntimeError("未能连接持有目标工程的 AEDT 会话，请重启建模器后重试。")
        project = _find_open_project(desktop, project_path)
        if project is None:
            previous_errors = list(desktop.odesktop.GetMessages("", "", 2))
            try:
                project = desktop.odesktop.OpenProject(str(project_path))
            except Exception as exc:
                errors = list(desktop.odesktop.GetMessages("", "", 2))
                details = "\n".join(errors[len(previous_errors):]) or str(exc)
                raise RuntimeError(f"无法打开 AEDT 工程：{project_path}\n{details}") from exc
        if not project:
            raise RuntimeError(f"无法打开 AEDT 工程：{project_path}")
        loaded_path = Path(project.GetPath()) / f"{project.GetName()}.aedt"
        if loaded_path.resolve() != project_path:
            raise ValueError(f"当前 AEDT 已打开另一路径下的同名工程：{loaded_path}\n请选择对应工程文件。")
        progress(f"已连接工程：{project_path}")
        types = {
            name: desktop.design_type(project.GetName(), name)
            for name in desktop.design_list(project.GetName())
        }
        if require_circuit:
            if config.circuit_design not in types:
                raise ValueError(f"工程中不存在 Maxwell Circuit Design：{config.circuit_design}")
            if types[config.circuit_design] != "Maxwell Circuit":
                raise ValueError(f"{config.circuit_design} 不是 Maxwell Circuit Design。")
        design_name = resolve_maxwell2d_design(types, config.maxwell_design)
        if design_name != config.maxwell_design:
            progress(f"已自动识别 Maxwell2D 模型：{design_name}")
        app = Maxwell2d(
            project=str(project_path),
            design=design_name,
            version=config.aedt_version,
            non_graphical=config.non_graphical,
            new_desktop=False,
            aedt_process_id=desktop.aedt_process_id,
            close_on_exit=False,
        )
        app._circuit_builder_owns_session = desktop._circuit_builder_owns_session
        return app
    except BaseException:
        _release_aedt(desktop, non_graphical=config.non_graphical)
        raise


def build_circuit(config: GUIConfig, progress) -> dict[str, Any]:
    """Open Maxwell, create/assign the external circuit, save, and release."""
    if build_accelerator_external_circuit is None or AcceleratorCircuitOptions is None:
        raise RuntimeError(f"Cannot import maxwell_circuit_toolkit: {TOOLKIT_IMPORT_ERROR}")
    if not config.project_path.exists():
        raise FileNotFoundError(f"AEDT 工程不存在：{config.project_path}")

    app = None
    primary_error: BaseException | None = None
    try:
        progress("正在导入 PyAEDT…")
        app = _connect_maxwell2d(config, progress)

        options = AcceleratorCircuitOptions(
            circuit_design=config.circuit_design,
            topology=config.topology,
            scr_gate_width_us=config.scr_gate_width_us,
            scr_freewheel=config.scr_freewheel,
            boost_use_scr=config.boost_use_scr,
            scr_hold_current=config.scr_hold_current,
            switch_model_name=config.switch_model_name,
            diode_model_name=config.diode_model_name,
            diode_model_parameters=config.diode_model_parameters,
            ron=config.ron,
            roff=config.roff,
            von=config.von,
            voff=config.voff,
            v1=config.v1,
            v2=config.v2,
            tr=config.tr,
            tf=config.tf,
            period=config.period,
            vpwl_fall_delta=config.vpwl_fall_delta,
            vpwl_end_position=config.vpwl_end_position,
            pulse_shunt_resistance=config.pulse_shunt_resistance,
            pos_on_prefix=config.pos_on_prefix,
            pos_dur_prefix=config.pos_dur_prefix,
            coil_resistance_prefix=config.coil_resistance_prefix,
            capacitance_prefix=config.capacitance_prefix,
            esr_prefix=config.esr_prefix,
            initial_voltage_variable=config.initial_voltage_variable,
            last_resistance_variable=config.last_resistance_variable,
            fallback_pos_on=config.fallback_pos_on,
            fallback_pos_dur=config.fallback_pos_dur,
            first_stage_position_on=config.first_stage_position_on,
            fallback_capacitance=config.fallback_capacitance,
            fallback_initial_voltage=config.fallback_initial_voltage,
            fallback_esr=config.fallback_esr,
            fallback_last_resistance=config.fallback_last_resistance,
            delete_existing_circuit=config.delete_existing,
            initial_position_mode=config.initial_position_mode,
            coil_length_prefix=config.coil_length_prefix,
        )

        netlist = config.project_path.with_name(
            f"{config.project_path.stem}_{config.circuit_design}.sph"
        )
        result = build_accelerator_external_circuit(
            app,
            options=options,
            netlist_path=netlist,
            progress=progress,
        )
        progress("正在保存 AEDT 工程…")
        try:
            app.save_project(str(config.project_path))
        except TypeError:
            app.save_project()

        return {
            "maxwell_design": app.design_name,
            "circuit_design": config.circuit_design,
            "winding_names": [getattr(x, "name", str(x)) for x in result.windings],
            "topology": result.topology,
            "boost_use_scr": config.boost_use_scr,
            "switch_count": len(result.switches),
            "pulse_count": len(result.pulses),
            "vpwl_count": len(result.vpwl_sources),
            "vpulse_count": len(result.vpulse_sources),
            "diode_count": len(result.diodes),
            "scr_blocking_diode_count": len(result.scr_blocking_diodes),
            "freewheel_diode_count": len(result.freewheel_diodes),
            "freewheel_current_probe_count": len(result.freewheel_current_probes),
            "gate_current_probe_count": len(result.gate_current_probes),
            "scr_gate_width_us": config.scr_gate_width_us,
            "resistor_count": len(result.resistors),
            "pulse_shunt_resistor_count": len(result.pulse_shunt_resistors),
            "storage_capacitor_count": len(result.storage_capacitors),
            "storage_esr_resistor_count": len(result.storage_esr_resistors),
            "capacitor_voltage_probe_count": len(result.capacitor_voltage_probes),
            "control_voltage_probe_count": len(result.control_voltage_probes),
            "last_resistor_count": len(result.return_resistors),
            "ground_count": len(result.grounds),
            "created_variables": dict(result.created_variables),
            "netlist_path": str(result.netlist_path or netlist),
            "projectile_move_reminder": projectile_move_reminder(config.initial_position_mode, config.coil_length_prefix),
        }
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if app is not None:
            try:
                progress("正在释放 PyAEDT/AEDT 会话…")
                _release_aedt(app, non_graphical=config.non_graphical)
            except Exception:
                if primary_error is None:
                    raise


def sync_external_circuit_parameters(config: GUIConfig, progress) -> dict[str, Any]:
    """Re-export the selected Circuit, import it, and bind Parameter Values."""
    if refresh_external_circuit_project_variables is None:
        raise RuntimeError(f"Cannot import maxwell_circuit_toolkit: {TOOLKIT_IMPORT_ERROR}")
    if not config.project_path.exists():
        raise FileNotFoundError(f"AEDT 工程不存在：{config.project_path}")

    netlist = config.project_path.with_name(
        f"{config.project_path.stem}_{config.circuit_design}.sph"
    )

    app = None
    primary_error: BaseException | None = None
    try:
        progress("正在导入 PyAEDT…")
        from ansys.aedt.core import MaxwellCircuit

        app = _connect_maxwell2d(config, progress, require_circuit=True)
        ensure_initial_position_variables(
            app,
            mode=config.initial_position_mode,
            coil_length_prefix=config.coil_length_prefix,
        )
        if config.circuit_design not in app.design_list:
            raise ValueError(f"工程中不存在 Maxwell Circuit Design：{config.circuit_design}")
        circuit = MaxwellCircuit(
            project=str(config.project_path),
            design=config.circuit_design,
            version=config.aedt_version,
            non_graphical=config.non_graphical,
            new_desktop=False,
            aedt_process_id=app.desktop_class.aedt_process_id,
            close_on_exit=False,
        )
        if circuit.design_type != "Maxwell Circuit":
            raise ValueError(f"{config.circuit_design} 不是 Maxwell Circuit Design。")
        netlist, mapping = refresh_external_circuit_project_variables(
            app, circuit,
            circuit_design=config.circuit_design,
            netlist_path=netlist,
            progress=progress,
        )
        progress("正在保存 AEDT 工程…")
        try:
            app.save_project(str(config.project_path))
        except TypeError:
            app.save_project()
        return {
            "maxwell_design": app.design_name,
            "circuit_design": config.circuit_design,
            "parameter_count": len(mapping),
            "parameters": list(mapping.keys()),
            "netlist_path": str(netlist),
        }
    except BaseException as exc:
        primary_error = exc
        raise
    finally:
        if app is not None:
            try:
                progress("正在释放 PyAEDT/AEDT 会话…")
                _release_aedt(app, non_graphical=config.non_graphical)
            except Exception:
                if primary_error is None:
                    raise


class CircuitBuilderGUI:
    def __init__(
        self,
        root: tk.Misc,
        *,
        settings: ConfigParser | None = None,
        config_path: str | Path = SCRIPT_DIR / "default.ini",
        log_dir: str | Path = SCRIPT_DIR / "logs",
        diode_parameters: dict[str, str] | None = None,
        project_path: tk.StringVar | None = None,
        maxwell_design: tk.StringVar | None = None,
        aedt_version: tk.StringVar | None = None,
        non_graphical: tk.BooleanVar | None = None,
        initial_position_mode: tk.StringVar | None = None,
        manage_window: bool = True,
    ) -> None:
        self.root = root
        if settings is None or diode_parameters is None:
            raise ValueError("CircuitBuilderGUI requires settings and diode_parameters from the main program")
        self.settings = settings
        self.config_path = Path(config_path)
        self.log_dir = Path(log_dir)
        defaults = self.settings["gui_defaults"]
        if manage_window:
            self.root.title("Maxwell 直线电磁加速器 External Circuit 建模器")
            self.root.minsize(940, 650)

        previous_path = defaults["last_project_path"].strip()
        self.project_path = project_path or tk.StringVar(value=previous_path)
        self.maxwell_design = maxwell_design or tk.StringVar(value=defaults["maxwell_design"])
        self.circuit_design = tk.StringVar(value=defaults["circuit_design"])
        self.aedt_version = aedt_version or tk.StringVar(value=defaults["aedt_version"])
        self.non_graphical = non_graphical or tk.BooleanVar(
            value=defaults.getboolean("non_graphical") if defaults["non_graphical"] else False
        )
        self.delete_existing = tk.BooleanVar(
            value=defaults.getboolean("delete_existing_circuit") if defaults["delete_existing_circuit"] else False
        )
        self.initial_position_mode = initial_position_mode or tk.StringVar(
            value=defaults.get("initial_position_mode", "absolute")
        )

        topology_pairs = available_topologies() if TOOLKIT_IMPORT_ERROR is None else [("single_boost", "单路Boost")]
        self.topology_pairs = topology_pairs
        self.topology_by_label = {label: key for key, label in topology_pairs}
        topology_key = self.settings.get("circuit", "topology").strip()
        default_label = next((label for key, label in topology_pairs if key == topology_key), None)
        if topology_key and default_label is None:
            raise ValueError(f"default.ini 中不支持的电路拓扑：{topology_key}")
        self.topology_display = tk.StringVar(value=default_label or "")
        boost_scr_setting = self.settings.get("scr", "boost_use_scr", fallback="").strip()
        self.boost_use_scr = tk.BooleanVar(
            value=self.settings.getboolean("scr", "boost_use_scr") if boost_scr_setting else False
        )
        self.scr_gate_width_us = tk.StringVar(
            value=self.settings.get("scr", "gate_width_us", fallback=f"{SCR_GATE_WIDTH_US:g}")
        )
        self.scr_hold_current = tk.StringVar(
            value=self.settings.get("scr", "hold_current", fallback=_DEFAULT_SCR_HOLD_CURRENT)
        )
        freewheel_setting = self.settings.get("scr", "freewheel", fallback="").strip()
        self.scr_freewheel = tk.BooleanVar(
            value=self.settings.getboolean("scr", "freewheel") if freewheel_setting else True
        )

        switch = self.settings["voltage_controlled_switch"]
        initial = self.settings["initial_values"]
        prefixes = self.settings["variable_prefixes"]
        self.switch_model_name = tk.StringVar(value=switch["model_name"])
        self.diode_model_name = tk.StringVar(value=self.settings.get("diode", "model_name"))
        self.diode_parameters = dict(diode_parameters)
        self.ron = tk.StringVar(value=switch["Ron"])
        self.roff = tk.StringVar(value=switch["Roff"])
        # Only conventional Boost uses these settings. Validate them when selected.
        self.von = tk.StringVar(value=switch.get("Von", ""))
        self.voff = tk.StringVar(value=switch.get("Voff", ""))
        self.v1 = tk.StringVar(value=self.settings.get("vpulse", "V1", fallback=""))
        self.v2 = tk.StringVar(value=self.settings.get("vpulse", "V2", fallback=""))
        self.tr = tk.StringVar(value=self.settings.get("vpulse", "Tr", fallback=""))
        self.tf = tk.StringVar(value=self.settings.get("vpulse", "Tf", fallback=""))
        self.period = tk.StringVar(value=self.settings.get("vpulse", "Period", fallback=""))
        self.vpwl_fall_delta = self.settings.get("vpwl", "fall_delta", fallback="").strip()
        self.vpwl_end_position = self.settings.get("vpwl", "end_position", fallback="").strip()
        self.pulse_shunt_resistance = tk.StringVar(
            value=self.settings.get("vpulse", "shunt_resistance", fallback="")
        )
        self.fallback_pos_on = tk.StringVar(value=initial["pos_on"])
        self.fallback_pos_dur = tk.StringVar(value=initial["pos_dur"])
        self.first_stage_position_on = initial["first_stage_pos_on"].strip()
        self.fallback_capacitance = tk.StringVar(value=initial["capacitance"])
        self.fallback_initial_voltage = tk.StringVar(value=initial["initial_voltage"])
        self.fallback_esr = tk.StringVar(value=initial["esr"])
        self.fallback_last_resistance = initial["last_resistance"]
        self.pos_on_prefix = prefixes["pos_on"]
        self.pos_dur_prefix = prefixes["pos_dur"]
        self.coil_resistance_prefix = prefixes["r_dc"]
        self.capacitance_prefix = prefixes["capacitance"]
        self.esr_prefix = prefixes["esr"]
        self.initial_voltage_variable = prefixes["initial_voltage"]
        self.last_resistance_variable = prefixes["last_resistance"]
        self.coil_length_prefix = prefixes["length"]

        self.status = tk.StringVar(value="就绪。请选择包含 External Winding 的 Maxwell 工程。")
        self.events: queue.Queue[tuple[str, Any]] = queue.Queue()
        self.worker: threading.Thread | None = None

        self._build_ui()
        self.topology_display.trace_add("write", self._update_scr_controls)
        self.boost_use_scr.trace_add("write", self._update_scr_controls)
        self._update_scr_controls()
        self.initial_position_mode.trace_add("write", self._update_projectile_move_reminder)
        self._update_projectile_move_reminder()

    def _build_ui(self) -> None:
        general = ttk.Frame(self.root, padding=(12, 6))
        general.pack(fill="both", expand=True, padx=10, pady=6)

        ttk.Label(general, text="AEDT 工程文件").grid(row=0, column=0, sticky="w", pady=5)
        ttk.Entry(general, textvariable=self.project_path, width=76).grid(row=0, column=1, sticky="ew", padx=6)
        ttk.Button(general, text="浏览…", command=self._browse_project).grid(row=0, column=2)

        ttk.Label(general, text="Maxwell2D Design（留空自动识别）").grid(row=1, column=0, sticky="w", pady=5)
        ttk.Entry(general, textvariable=self.maxwell_design, width=32).grid(row=1, column=1, sticky="w", padx=6)

        ttk.Label(general, text="Maxwell Circuit Design").grid(row=2, column=0, sticky="w", pady=5)
        ttk.Entry(general, textvariable=self.circuit_design, width=32).grid(row=2, column=1, sticky="w", padx=6)

        ttk.Label(general, text="电路拓扑").grid(row=3, column=0, sticky="nw", pady=7)
        topology_controls = ttk.Frame(general)
        topology_controls.grid(row=3, column=1, columnspan=2, sticky="w", padx=6, pady=5)
        self.topology_combo = ttk.Combobox(
            topology_controls,
            textvariable=self.topology_display,
            values=[label for _key, label in self.topology_pairs],
            state="readonly",
            width=30,
        )
        self.topology_combo.grid(row=0, column=0, sticky="w")
        self.scr_gate_width_label = ttk.Label(topology_controls, text="SCR 门极脉冲时长（µs）")
        self.scr_gate_width_label.grid(row=0, column=1, padx=(20, 4))
        self.scr_gate_width_entry = ttk.Entry(topology_controls, textvariable=self.scr_gate_width_us, width=12)
        self.scr_gate_width_entry.grid(row=0, column=2)
        self.boost_use_scr_check = ttk.Checkbutton(
            topology_controls, text="Boost 使用流控 SCR（SW_I4）", variable=self.boost_use_scr
        )
        self.film_scr_note = ttk.Label(topology_controls, text="薄膜电容固定使用流控 SCR")
        self.scr_hold_current_label = ttk.Label(topology_controls, text="维持电流 $Ihold 缺失时初值")
        self.scr_hold_current_label.grid(row=1, column=1, padx=(20, 4), pady=(5, 0))
        self.scr_hold_current_entry = ttk.Entry(topology_controls, textvariable=self.scr_hold_current, width=12)
        self.scr_hold_current_entry.grid(row=1, column=2, pady=(5, 0))
        self.scr_freewheel_check = ttk.Checkbutton(
            topology_controls, text="每级启用续流二极管和电流表（D_Fw_n、Fw_n）", variable=self.scr_freewheel
        )
        self.boost_freewheel_note = ttk.Label(
            topology_controls, text="Boost 每级固定启用续流二极管和电流表（D_Fw_n、Fw_n）"
        )

        ttk.Label(general, text="AEDT 版本").grid(row=4, column=0, sticky="w", pady=5)
        ttk.Entry(general, textvariable=self.aedt_version, width=16).grid(row=4, column=1, sticky="w", padx=6)

        ttk.Checkbutton(
            general,
            text="非图形化模式",
            variable=self.non_graphical,
        ).grid(row=5, column=0, columnspan=3, sticky="w", pady=(12, 3))
        ttk.Checkbutton(
            general,
            text="同名 Maxwell Circuit Design 已存在时删除并重建",
            variable=self.delete_existing,
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=3)

        for row, (label, variable) in enumerate(
            (
                ("共享二极管模型名称", self.diode_model_name),
                (f"缺失 ${self.capacitance_prefix}_n 时初值", self.fallback_capacitance),
                (f"缺失 ${self.initial_voltage_variable} 时初值", self.fallback_initial_voltage),
                (f"缺失 ${self.esr_prefix}_n 时初值", self.fallback_esr),
            ),
            start=7,
        ):
            ttk.Label(general, text=label).grid(row=row, column=0, sticky="w", pady=5)
            ttk.Entry(general, textvariable=variable, width=30).grid(row=row, column=1, sticky="w", padx=6)

        initial_position_controls = ttk.Frame(general)
        initial_position_controls.grid(row=11, column=0, columnspan=3, sticky="w", pady=(8, 0))
        ttk.Label(initial_position_controls, text="初始位置：").pack(side="left")
        for label, mode in (("绝对初始位置", INITIAL_POSITION_ABSOLUTE), ("归一化初始位置", INITIAL_POSITION_NORMALIZED)):
            ttk.Radiobutton(
                initial_position_controls, text=label, variable=self.initial_position_mode, value=mode
            ).pack(side="left", padx=8)

        self.move_reminder_label = tk.Label(
            general,
            text=(
                "\u91cd\u8981\u63d0\u793a\uff1a"
                + PROJECTILE_MOVE_REMINDER
                + "\uff1b\u70b9\u51fb\u672c\u884c\u590d\u5236 Moving Vector"
            ),
            fg="#a00000",
            anchor="w",
            justify="left",
            cursor="hand2",
        )
        self.move_reminder_label.grid(row=12, column=0, columnspan=3, sticky="ew", pady=(12, 3))
        self.move_reminder_label.bind("<Button-1>", self._copy_projectile_move_vector)
        ttk.Button(general, text="打开 default.ini", command=lambda: os.startfile(self.config_path)).grid(
            row=13, column=2, sticky="e", pady=(6, 3)
        )
        general.columnconfigure(1, weight=1)

        bottom = ttk.Frame(self.root, padding=(10, 0, 10, 10))
        bottom.pack(fill="x")
        self.progress = ttk.Progressbar(bottom, mode="indeterminate", length=180)
        self.progress.pack(side="left", padx=(0, 10))
        ttk.Label(bottom, textvariable=self.status).pack(side="left", fill="x", expand=True)
        self.build_button = ttk.Button(bottom, text="生成并回写 External Circuit", command=self._start_build)
        self.build_button.pack(side="right")
        self.sync_button = ttk.Button(
            bottom,
            text="导出 Circuit 并同步 Parameter Values",
            command=self._start_sync_parameters,
        )
        self.sync_button.pack(side="right", padx=(0, 8))

    def _update_scr_controls(self, *_args: Any) -> None:
        topology = self.topology_by_label.get(self.topology_display.get())
        is_film = topology == TOPOLOGY_FILM_CAPACITOR_SCR
        state = "normal" if topology and (is_film or self.boost_use_scr.get()) else "disabled"
        for widget in (self.scr_gate_width_label, self.scr_gate_width_entry,
                       self.scr_hold_current_label, self.scr_hold_current_entry):
            widget.configure(state=state)
        for widget in (self.boost_use_scr_check, self.film_scr_note,
                       self.scr_freewheel_check, self.boost_freewheel_note):
            widget.grid_remove()
        if topology:
            mode = self.film_scr_note if is_film else self.boost_use_scr_check
            mode.grid(row=1, column=0, sticky="w", pady=(5, 0))
            freewheel = self.scr_freewheel_check if is_film else self.boost_freewheel_note
            freewheel.grid(row=2, column=0, columnspan=3, sticky="w", pady=(5, 0))

    def _update_projectile_move_reminder(self, *_args: Any) -> None:
        self.move_reminder_label.configure(
            text="重要提示：" + projectile_move_reminder()
            + "；点击本行复制 Moving Vector",
            wraplength=1000,
        )

    def _copy_projectile_move_vector(self, _event: Any = None) -> None:
        vector = projectile_move_vector()
        self.root.clipboard_clear()
        self.root.clipboard_append(vector)
        self.root.update_idletasks()
        self.status.set(f"已复制 Moving Vector：{vector}")

    def _browse_project(self) -> None:
        initial = Path(self.project_path.get())
        path = filedialog.askopenfilename(
            title="选择 Maxwell AEDT 工程",
            initialdir=str(initial.parent) if initial.parent.exists() else str(SCRIPT_DIR),
            filetypes=[("Ansys Electronics Desktop project", "*.aedt"), ("All files", "*.*")],
        )
        if path:
            self.project_path.set(path)

    def _collect_config(self) -> GUIConfig:
        path = Path(self.project_path.get().strip())
        if not str(path):
            raise ValueError("请选择 AEDT 工程文件。")
        if path.suffix.lower() != ".aedt":
            raise ValueError("工程文件必须是 .aedt。")
        maxwell_design = self.maxwell_design.get().strip()
        circuit_design = self.circuit_design.get().strip()
        if not circuit_design:
            raise ValueError("Maxwell Circuit Design 名称不能为空。")
        version = self.aedt_version.get().strip() or None
        topology_label = self.topology_display.get().strip()
        topology = self.topology_by_label.get(topology_label)
        if topology is None:
            raise ValueError(f"未知电路拓扑：{topology_label}")
        is_film = topology == TOPOLOGY_FILM_CAPACITOR_SCR
        boost_use_scr = not is_film and self.boost_use_scr.get()
        gate_width_us = SCR_GATE_WIDTH_US
        hold_current = _DEFAULT_SCR_HOLD_CURRENT
        if is_film or boost_use_scr:
            message = "SCR 门极脉冲时长必须是大于 0 的有限数值，单位为 µs。"
            try:
                gate_width_us = float(self.scr_gate_width_us.get().strip())
            except ValueError as exc:
                raise ValueError(message) from exc
            if not math.isfinite(gate_width_us) or gate_width_us <= 0:
                raise ValueError(message)
            hold_current = self.scr_hold_current.get().strip()
            if not hold_current:
                raise ValueError("请填写 $Ihold 缺失时的维持电流初值，例如 1.5A。")
        else:
            for label, var in (
                ("Von", self.von), ("Voff", self.voff),
                ("V1", self.v1), ("V2", self.v2), ("Tr", self.tr), ("Tf", self.tf),
                ("Period", self.period), ("VPULSE 并联电阻", self.pulse_shunt_resistance),
            ):
                if not var.get().strip():
                    raise ValueError(f"{label} 不能为空。")
            if not self.vpwl_fall_delta or not self.vpwl_end_position:
                raise ValueError("VPWL 的 fall_delta 和 end_position 不能为空。")
        for label, var in (
            ("共享开关模型名称", self.switch_model_name),
            ("共享二极管模型名称", self.diode_model_name),
            ("Ron", self.ron), ("Roff", self.roff),
            (f"{self.pos_on_prefix} 回退值", self.fallback_pos_on),
            (f"{self.pos_dur_prefix} 回退值", self.fallback_pos_dur),
            ("$C_n 初值", self.fallback_capacitance),
            (f"${self.initial_voltage_variable} 初值", self.fallback_initial_voltage),
            ("ESR 初值", self.fallback_esr),
        ):
            if not var.get().strip():
                raise ValueError(f"{label} 不能为空。")
        if not self.first_stage_position_on:
            raise ValueError("first_stage_pos_on 不能为空。")
        return GUIConfig(
            project_path=path,
            maxwell_design=maxwell_design,
            circuit_design=circuit_design,
            topology=topology,
            scr_gate_width_us=gate_width_us,
            scr_freewheel=self.scr_freewheel.get() if is_film else True,
            boost_use_scr=boost_use_scr,
            scr_hold_current=hold_current,
            aedt_version=version,
            non_graphical=bool(self.non_graphical.get()),
            delete_existing=bool(self.delete_existing.get()),
            switch_model_name=self.switch_model_name.get().strip(),
            diode_model_name=self.diode_model_name.get().strip(),
            diode_model_parameters=dict(self.diode_parameters),
            ron=self.ron.get().strip(),
            roff=self.roff.get().strip(),
            von=self.von.get().strip(),
            voff=self.voff.get().strip(),
            v1=self.v1.get().strip(),
            v2=self.v2.get().strip(),
            tr=self.tr.get().strip(),
            tf=self.tf.get().strip(),
            period=self.period.get().strip(),
            vpwl_fall_delta=self.vpwl_fall_delta,
            vpwl_end_position=self.vpwl_end_position,
            pulse_shunt_resistance=self.pulse_shunt_resistance.get().strip(),
            pos_on_prefix=self.pos_on_prefix,
            pos_dur_prefix=self.pos_dur_prefix,
            coil_resistance_prefix=self.coil_resistance_prefix,
            capacitance_prefix=self.capacitance_prefix,
            esr_prefix=self.esr_prefix,
            initial_voltage_variable=self.initial_voltage_variable,
            last_resistance_variable=self.last_resistance_variable,
            fallback_pos_on=self.fallback_pos_on.get().strip(),
            fallback_pos_dur=self.fallback_pos_dur.get().strip(),
            first_stage_position_on=self.first_stage_position_on,
            fallback_capacitance=self.fallback_capacitance.get().strip(),
            fallback_initial_voltage=self.fallback_initial_voltage.get().strip(),
            fallback_esr=self.fallback_esr.get().strip(),
            fallback_last_resistance=self.fallback_last_resistance,
            initial_position_mode=validate_initial_position_mode(self.initial_position_mode.get()),
            coil_length_prefix=self.coil_length_prefix,
        )

    def _start_build(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            return
        try:
            config = self._collect_config()
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc), parent=self.root)
            return
        if TOOLKIT_IMPORT_ERROR is not None:
            messagebox.showerror(
                "函数库加载失败",
                f"无法加载 maxwell_circuit_toolkit。\n\n{TOOLKIT_IMPORT_ERROR}",
                parent=self.root,
            )
            return

        self.build_button.configure(state="disabled")
        self.sync_button.configure(state="disabled")
        self.progress.start(12)
        self.status.set("正在启动电路建模任务…")
        self.worker = threading.Thread(target=self._worker, args=(config,), daemon=True)
        self.worker.start()
        self.root.after(100, self._poll_events)

    def _start_sync_parameters(self) -> None:
        if self.worker is not None and self.worker.is_alive():
            return
        try:
            config = self._collect_config()
        except Exception as exc:
            messagebox.showerror("参数错误", str(exc), parent=self.root)
            return
        if TOOLKIT_IMPORT_ERROR is not None:
            messagebox.showerror(
                "函数库加载失败",
                f"无法加载 maxwell_circuit_toolkit。\n\n{TOOLKIT_IMPORT_ERROR}",
                parent=self.root,
            )
            return

        self.build_button.configure(state="disabled")
        self.sync_button.configure(state="disabled")
        self.progress.start(12)
        self.status.set("正在导出 Circuit 并同步 Parameter Values…")
        self.worker = threading.Thread(target=self._sync_worker, args=(config,), daemon=True)
        self.worker.start()
        self.root.after(100, self._poll_events)

    def _sync_worker(self, config: GUIConfig) -> None:
        try:
            result = sync_external_circuit_parameters(
                config, lambda msg: self.events.put(("progress", msg))
            )
        except Exception as exc:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.log_dir / "maxwell_circuit_parameter_sync_error.log"
            try:
                log_path.write_text(traceback.format_exc(), encoding="utf-8")
            except Exception:
                pass
            self.events.put(("error", (exc, log_path, "参数同步")))
        else:
            self.events.put(("sync_done", result))

    def _worker(self, config: GUIConfig) -> None:
        try:
            result = build_circuit(config, lambda msg: self.events.put(("progress", msg)))
        except Exception as exc:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            log_path = self.log_dir / "maxwell_circuit_builder_error.log"
            try:
                log_path.write_text(traceback.format_exc(), encoding="utf-8")
            except Exception:
                pass
            self.events.put(("error", (exc, log_path, "建模")))
        else:
            self.events.put(("done", result))

    def _poll_events(self) -> None:
        try:
            while True:
                kind, payload = self.events.get_nowait()
                if kind == "progress":
                    self.status.set(str(payload))
                elif kind == "error":
                    exc, log_path, operation = payload
                    self.progress.stop()
                    self.build_button.configure(state="normal")
                    self.sync_button.configure(state="normal")
                    self.status.set(f"External Circuit {operation}失败。")
                    messagebox.showerror(
                        f"{operation}失败",
                        f"{exc}\n\n完整 traceback：\n{log_path}",
                        parent=self.root,
                    )
                    return
                elif kind == "sync_done":
                    self.maxwell_design.set(payload["maxwell_design"])
                    self.progress.stop()
                    self.build_button.configure(state="normal")
                    self.sync_button.configure(state="normal")
                    names = list(payload.get("parameters", []))
                    preview = ", ".join(names)
                    if len(preview) > 800:
                        preview = preview[:800] + "…"
                    self.status.set(
                        f"完成：已导入 Circuit 并同步 {int(payload['parameter_count'])} 个 Parameter Values 映射。"
                    )
                    messagebox.showinfo(
                        "Parameter Values 同步完成",
                        f"Maxwell2D 模型：{payload['maxwell_design']}\n"
                        f"已重新导出并导入 {payload['circuit_design']}，将 {payload['parameter_count']} 个 External Circuit 参数映射为同名项目全局变量。\n"
                        f"Netlist：{payload['netlist_path']}\n\n"
                        f"映射：{preview}",
                        parent=self.root,
                    )
                    return
                elif kind == "done":
                    self.maxwell_design.set(payload["maxwell_design"])
                    self.progress.stop()
                    self.build_button.configure(state="normal")
                    self.sync_button.configure(state="normal")
                    count = int(payload["switch_count"])
                    vpwl_count = int(payload.get("vpwl_count", 0))
                    vpulse_count = int(payload.get("vpulse_count", 0))
                    diode_count = int(payload.get("diode_count", 0))
                    blocking_count = int(payload.get("scr_blocking_diode_count", 0))
                    blocking_summary = (
                        f"SCR 串联阻断二极管 D_SCR_n：{blocking_count}\n" if blocking_count else ""
                    )
                    freewheel_diode_count = int(payload.get("freewheel_diode_count", 0))
                    freewheel_probe_count = int(payload.get("freewheel_current_probe_count", 0))
                    freewheel_note = "Results/BranchCurrent 已核对" if freewheel_probe_count else "未启用"
                    resistor_count = int(payload.get("resistor_count", 0))
                    shunt_count = int(payload.get("pulse_shunt_resistor_count", 0))
                    shunt_note = f"（{self.pulse_shunt_resistance.get()}）" if shunt_count else ""
                    storage_cap_count = int(payload.get("storage_capacitor_count", 0))
                    storage_esr_count = int(payload.get("storage_esr_resistor_count", 0))
                    capacitor_probe_count = int(payload.get("capacitor_voltage_probe_count", 0))
                    control_probe_count = int(payload.get("control_voltage_probe_count", 0))
                    last_resistor_count = int(payload.get("last_resistor_count", 0))
                    created = payload["created_variables"]
                    topology = str(payload.get("topology", TOPOLOGY_SINGLE_BOOST))
                    topology_label = topology_display_name(topology)
                    if payload.get("boost_use_scr"):
                        topology_label += "（流控 SCR）"
                    if topology == TOPOLOGY_FILM_CAPACITOR_SCR or payload.get("boost_use_scr"):
                        switch_summary = (
                            f"主开关 SW_I4：{count}\n"
                            f"维持电流 $Ihold：{created.get('$Ihold', '沿用工程已有值')}\n"
                            f"门极脉冲设定时长：{payload['scr_gate_width_us']:g} µs（SW_V4 定时）\n"
                            f"门极电流表 Gate_n：{payload['gate_current_probe_count']}\n"
                            "求解后在 Results 中查看实际门极电流 BranchCurrent(VGate_n)，n 为级号。\n"
                        )
                    else:
                        switch_summary = f"SW_V4：{count}\n"
                    self.status.set(f"完成：{topology_label}，{count} 级 External Circuit 已回写 Maxwell。")
                    created_text = ", ".join(created.keys()) if created else "无（所需项目变量均已存在）"
                    if len(created_text) > 500:
                        created_text = created_text[:500] + "…"
                    messagebox.showinfo(
                        "External Circuit 建模完成",
                        f"拓扑：{topology_label}\n"
                        f"Winding 数量：{count}\n"
                        f"{switch_summary}"
                        f"VPWL：{vpwl_count}\n"
                        f"VPULSE：{vpulse_count}\n"
                        f"DIODE：{diode_count}\n"
                        f"{blocking_summary}"
                        f"储能电容续流二极管 D_Fw_n：{freewheel_diode_count}\n"
                        f"续流电流表 Fw_n：{freewheel_probe_count}（{freewheel_note}）\n"
                        f"线圈串联电阻：{resistor_count}（R=${self.coil_resistance_prefix}_n）\n"
                        f"位置电压源并联电阻：{shunt_count}{shunt_note}\n"
                        f"储能电容：{storage_cap_count}（C=${self.capacitance_prefix}_n，IC=${self.initial_voltage_variable}）\n"
                        f"储能电容ESR：{storage_esr_count}（R=${self.esr_prefix}_n）\n"
                        f"电容电压探针 VC_n：{capacitor_probe_count}\n"
                        f"控制电压探针 CTRL_n：{control_probe_count}\n"
                        f"末级二极管返回电阻：{last_resistor_count}（R=${self.last_resistance_variable}）\n"
                        f"共享开关模型：{self.switch_model_name.get()}\n"
                        f"共享二极管模型：{self.diode_model_name.get() if diode_count else '未使用'}\n"
                        f"Netlist：{payload['netlist_path']}\n\n"
                        f"本次新建项目变量：{created_text}\n\n"
                        f"动子位置提醒：\n{payload['projectile_move_reminder']}",
                        parent=self.root,
                    )
                    return
        except queue.Empty:
            pass

        if self.worker is not None and self.worker.is_alive():
            self.root.after(100, self._poll_events)
        else:
            # A worker should always post done/error.  This fallback prevents a
            # stuck disabled button if a very unusual interpreter-level failure occurs.
            self.progress.stop()
            self.build_button.configure(state="normal")
            self.sync_button.configure(state="normal")


def main() -> None:
    raise RuntimeError("Run maxwell_accelerator_builder.pyw instead")


if __name__ == "__main__":
    main()
