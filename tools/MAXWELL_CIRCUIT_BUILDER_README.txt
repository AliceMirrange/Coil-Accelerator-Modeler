Maxwell Circuit 电路生成器
================================
版本 2.0.1

入口：maxwell_accelerator_builder.pyw 的“External Circuit 生成器”页
配置：default.ini
单路 Boost 和奇偶 Boost 都可勾选“Boost 使用流控 SCR（SW_I4）”。默认沿用原压控开关。
选择薄膜电容+模拟SCR (SW_I4) 后可直接填写门极时长并选择是否启用各级续流支路。

电压探针
--------
生成 Circuit 时，三种拓扑都会为每级添加两个 VoltmeterG：
  VC_n   -> 第 n 级储能电容的正极 n1
  CTRL_n -> 第 n 级控制信号源（VPWL 或 VPULSE）的正极 n1
探针为单端对地测量，原生输入脚为 n2，参考地由元件内部提供。
元件 Name 分别为 VC_1、VC_2、…和 CTRL_1、CTRL_2、…；Maxwell 自动添加
原生前缀 I，所以图中的 LabelID 与导出网表名称为 IVC_1、ICTRL_1 等。
重新生成电路后生效，完成提示会列出两类探针的数量。

连接已有工程
------------
同时打开多个 AEDT 实例时，程序优先连接持有所选工程的会话，并核对完整
文件路径。已打开的工程直接复用，不会在另一实例中重复打开。
任务结束后保留原来打开的会话；进度信息显示实际连接的工程路径。

留空默认值
----------
default.ini 中的选项可以留空。GUI 文本框与下拉框按配置保持空白；单选项
保持未选择，复选框保持未勾选。启动时不因空值而报错。
last_project_path 留空时，工程路径框保持空白，不再根据 project_filename
自动生成路径。python_executable 留空时，选择框保持空白并使用当前运行环境。
需要的参数在执行相应任务时校验。

模型与电路名称（v1.1.3）
-----------------------
Maxwell2D Design 应填写几何模型的名称，例如 Plate_LV1。
Maxwell Circuit Design 填写电路的名称，例如 AcceleratorExternalCircuit。
两者是工程中的不同 Design。Maxwell2D 名称留空或填错时，程序会读取 Design
类型；若工程只有一个 Maxwell2D 模型则自动选中，并在任务完成后回填名称。
有多个 Maxwell2D 模型时，请从错误提示列出的名称中明确填写一个模型名。
旧工程中 $proj_initZ_norm 等初始位置变量即使大小写不同，也会沿用已有名称
与数值，避免重复创建变量。

Python 环境与键盘导航（v1.1.2）
--------------------------------
在主窗口顶部浏览选择目标 Python 环境的 python.exe 或 pythonw.exe，点击“应用并重启”。
所选环境应包含 tkinter，并已安装建模所需的 PyAEDT。切换会保留两页已填写的参数、参数表和当前标签页。
成功切换后，解释器路径保存到 default.ini 的 python_executable，下次启动自动沿用。
线圈参数表可使用上下左右方向键切换输入框，自动跳过禁用项并滚动到目标位置。
Tab 继续用于导航，Shift/Ctrl 加方向键可用于编辑当前文本。

初始位置（v1.1.2）
------------------
Moving Vector 始终填写 0,0,$proj_initZ。建立 Maxwell2D 模型时，程序已预先添加 $proj_initZ_Norm 和 $proj_initZ。
绝对初始位置模式默认 $proj_initZ=0。归一化模式令 $proj_initZ=$proj_initZ_Norm*$coil_Len_1，归一化系数默认 0。
若修改 default.ini 的 length 前缀，表达式中的首级长度变量会使用对应前缀。
从归一化模式切回绝对模式时，$proj_initZ 重置为 0。后续手动填写的显式绝对位置会保留。
生成 Circuit、导出同步或准备 Optimetrics 时，程序会同步所选初始位置模式。

默认工程文件：
E:/Ansys/Maxwell/LinearAcceleratorGenerator/LinearAccelerator_20260807_205932.aedt

导出 Circuit 并同步 Parameter Values（v1.1.1）
------------------------------------------
选择已有的 Maxwell2D Design 和 Maxwell Circuit Design 后，直接点击
“导出 Circuit 并同步 Parameter Values”。无需先生成过 .sph，程序会：
1. 从指定名称的现有 Maxwell Circuit 重新导出 .sph。
2. 删除未被电路引用的 .PARAM/.EXPRESSION 定义，保留电路参数的完整递归依赖，
   然后将该 .sph 导入 Maxwell 的 External Circuit excitation。
3. 从本次导出的网表中找出实际出现的独立项目全局变量，把 Parameter Values
   选项卡的 Value 写为同名变量，例如 $C_1 -> $C_1。
   dependent variables（如 $coil_R_1）不参与。
4. 保存 AEDT 工程。修改 Circuit 后可再次点击，同步会重新导出最新网表。

AEDT 2024 R2 的 SPH 导入器会截断过长的物理行。例如原生导出中未被电路使用的
$mass_coil 公式长达 635 字节，会导致尾部被误识别为不支持的器件名。
程序导出后自动清理无关定义；若电路必需的记录仍超过 510 字节，会提示先将公式
拆成较短的项目变量。清理仅作用于 SPH 文件，不修改工程中的质量计算变量。
导入与 Parameter Values 更新后检查 AEDT 新增错误消息；PyAEDT 返回 True
而 AEDT 报解析错误时，界面显示失败，不再误报成功。
导入后直接查询 Maxwell Design 的 Results/BranchCurrent。启用续流时核对各级
BranchCurrent(VFw_n)，SCR 还会核对各级 BranchCurrent(VGate_n)。
缺少已生成的探针或没有瞬态分析设置时会明确报错。
原生手动导出不会经过清理。手动处理现有 SPH 可调用
prepare_external_circuit_netlist(path)，或使用“导出 Circuit 并同步 Parameter Values”。

工作目录的 t91703 plate test.aedt 副本已验证：28 个参数成功映射；将 $C_1
改为 800uF 后，MaxCircuit 新导出的网表中 $C_1=0.0008F。原工程未修改。
同一副本的 Setup1 已在单核设置下完成瞬态求解；该工程的机械瞬态不支持
多核自动 HPC 时间分解法。
此版本还包含默认 Optimetrics 目标 Moving1.Position <= 200mm 的改动。

固定引脚原则（v0.11.1）
-----------------------
本版以 2026-08-08 实机 Maxwell Circuit Component/Pin Survey 的原始 AEDT 返回为依据。
普通元件全部使用固定 native pin 名；不按 GetComponentPins() 列表位置、屏幕坐标、旋转结果或候选名称推断语义。

固定 pin 映射
-------------
SW_V4：
  n1 = main_1
  n2 = main_2
  n3 = control+
  n4 = control-

VPULSE：
  n1 = positive (+)
  n2 = negative (-)

VPWL：
  n1 = positive (+)
  n2 = negative (-)

Winding：
  n1 = left
  n2 = right

Res：
  n1 = left (0°)
  n2 = right (0°)

DIODE：
  n1 = anode
  n2 = cathode

Cap：
  n1 = positive (+)，初始电压的正参考端
  n2 = negative (-)，初始电压的负参考端

朝向
----
SW_V4：放置 0° 后连续 3 次 +90° 逆时针 Rotate，不 Flip。
VPWL/VPULSE：保持默认 0°，不执行 Rotate；因此竖直，n1 在上（+），n2 在下（-）。
R_VPULSE：放置 0° 后执行 1 次 +90° 逆时针 Rotate；因此竖直，n2 在上、n1 在下。
Cap：放置 0° 后执行 3 次 +90° 逆时针 Rotate；正极 n1 在上、负极 n2 在下。
R_ESR：放置 0° 后执行 1 次 +90° 逆时针 Rotate，n2 在上、n1 在下。
Winding / R_coil / DIODE：保持默认 0°。

单路Boost固定接线
-----------------
储能支路（两种 Boost 共用）：
  Winding_n.n1 -> C_storage_n.n1（正极）
  C_storage_n.n2（负极）-> R_ESR_n.n2
  R_ESR_n.n1 -> Ground

储能电容续流支路（single_boost、odd_even_boost 每级固定添加）：
  C_storage_n.n1（正极）-> D_Fw_n.n2（阴极）
  D_Fw_n.n1（阳极）-> Fw_n.n2（负端）
  Fw_n.n1（正端）-> 独立 Ground
电流表的 Name 固定为 Fw_n，编号沿用线圈级号。电流表正端直接接地，
不得接到电容负极、ESR 上端或其他级的开关节点。
续流支路位于电容右侧，二极管阴极向上，电流表正端向下。
普通 Boost 级间距为 2900 mil，增加 SCR 后为 3600 mil。薄膜电容级间距为 3300 mil。
二极管直接以 90°、电流表直接以 180° 创建，避免旋转前临时引脚吸附到控制回路。
原有主二极管 DIODE_n、储能 ESR 与级联接线保持不变。
薄膜电容+模拟SCR 可选择同样的支路，阴极接 C_film_n 正极。重新生成后，完成提示会列出
续流二极管 D_Fw_n 与电流表 Fw_n 的数量。
重建同名 Circuit 时会先重命名旧设计，再创建同名新设计，最后删除旧设计，
避免 AEDT 2024 R2 的已删除设计名称占用问题。

普通 Boost 的主回路
  Winding_n.n2 -> R_coil_n.n1
  R_coil_n.n2   -> DIODE_n.n1
  R_coil_n.n2   -> SW_n.n1
  SW_n.n2       -> Ground

普通 Boost 的控制回路
  VPULSE_n.n1 -> SW_n.n3       source+ / control+
  SW_n.n4     -> Ground         control-
  VPULSE_n.n2 -> Ground         source-

VPULSE 并联电阻（阻值由 INI 的 vpulse.shunt_resistance 设置）：
  R_VPULSE_n.n2 -> VPULSE_n.n1  （上端对上端）
  R_VPULSE_n.n1 -> VPULSE_n.n2  （下端对下端）
  R_VPULSE_n.R = default.ini 中的配置值

级联：
  DIODE_n.n2 -> Winding_(n+1).n1
末级返回：
  DIODE_N.n2 -> R_last.n1
  R_last.n2  -> Winding_N.n1
  R_last.R   = $Rlast（前缀及缺失时初值由 default.ini 设置）

奇偶Boost固定级联
-----------------
奇数链：
  DIODE_(2n+1).n2 -> C_storage_(2n+3).n1（电容正极）
偶数链：
  DIODE_(2n).n2   -> C_storage_(2n+2).n1（电容正极）

奇数级显示在上排，偶数级显示在下排，同奇偶级在各自排内从左到右排列。
两条链分别闭合，两个返回电阻共用项目变量 $Rlast：
  最后偶数级 DIODE_(2n).n2   -> R_last_even -> C_storage_(2n).n1
  最后奇数级 DIODE_(2n-1).n2 -> R_last_odd  -> C_storage_(2n-1).n1
奇偶Boost至少需要 2 级，以保证奇数链和偶数链各有一级。

删除的旧逻辑
------------
仍保持删除：
- _switch_semantic_pins()
- _vpulse_polarity_pins()
- _left_right_pin_names() / 按坐标判断端子功能
- _component_pin_names_by_x()
- _require_same_net() / WireId 事后网络一致性检查
- VPULSE 正负端自动防短检查
- validate_single_boost_netlist()
- AcceleratorCircuitOptions.validate_exported_netlist
- 对任何普通多引脚元件的候选名称回退或自动交换。

Ground / GPort
--------------
Ground 是 GPort@... schematic port，原生 GetComponentPins() 可返回空。
仅 Ground 使用 PyAEDT component.pins[0] 提供的唯一 synthetic pin。

未勾选 SCR 时的 Boost 位置源默认值
----------------------------------
Type = POS
V1   = 0V
V2   = 1.2*$V
Tr   = 0
Tf   = 0
Td   = $POSon_1（第一级）或 $POSon_n-$proj_initZ（第二级起）
Pw   = $POSdur_n
Period 默认 = 1e9mm

第一级改用 Type=POS 的 VPWL，四个点为：
  T1=$POSon_1, V1=1.2*$V
  T2=$POSdur_1, V2=1.2*$V
  T3=$POSdur_1+0.01mm, V3=0V
  T4=1e9mm, V4=0V
第一级 $POSon_1=-1000mm，不优化。

缺失的 $POSon_n / $POSdur_n 一次性批量建立；已存在变量不覆盖。
缺失的 $proj_initZ 默认建立为 0mm；已存在变量不覆盖。
生成器页面和完成对话框提醒：在绘制完动子后，沿Z+方向执行Move操作，Moving Vector为(0,0,$proj_initZ)。

归一化初始位置（v1.1.0）
-----------------------
两页的“绝对初始位置 / 归一化初始位置”单选框共享选择；启动默认值由
[gui_defaults] initial_position_mode = absolute 或 normalized 决定。
绝对模式保留上述 $proj_initZ 逻辑及 0–12mm 优化范围。
归一化模式使用无单位的 $proj_initZ_Norm，缺失时为 0，允许 0–1（含边界）。
已有合法值保持不变；带单位、越界、非实数或非有限数值会报错。
归一化模式的 Moving Vector 仍为 0,0,$proj_initZ。
  $proj_initZ = $proj_initZ_Norm*$coil_Len_1
第二级起 VPULSE 使用 Td=$POSon_n-$proj_initZ。
线圈长度变量名始终遵循 [variable_prefixes] length。设为 Coil_Len 时，
上述表达式中的 $coil_Len_1 对应替换为 $Coil_Len_1。
第一级保持原有预触发逻辑。提示行可点击复制当前模式的 Moving Vector。
更换模式后，重新生成 External Circuit、添加 Optimization Setup，并在 AEDT 中
同步修改动子的 Move 向量。程序不会自动重写用户已经绘制的动子或 Move 历史。
Optimetrics 只启用所选初始位置变量；归一化范围为无单位的 Min=0、Max=1。

流控 SCR 的选择与参数
----------------------
在 External Circuit 生成器中选择单路 Boost 或奇偶 Boost，勾选“Boost 使用流控 SCR（SW_I4）”。
薄膜电容固定使用 SCR。输入门极脉冲时长（µs）后，点“生成并回写 External Circuit”。
从旧版升级或改变接法、门极时长时需要重建。单独导出已有电路不会替换其中的元件。

default.ini 中的默认值如下。旧配置缺少这些键时采用相同默认值。
[scr]
boost_use_scr = false
gate_width_us = 100
hold_current = 1.5A
freewheel = true

$Ihold 是项目维持电流。生成器只在缺失时创建它，已有的值或表达式会保留。
如需改变已有工程的维持电流，在项目变量表修改 $Ihold 并同步外电路参数。
薄膜电容可取消“每级启用续流二极管和电流表”。启用时各级连接如下。
  Ground -> Fw_n.n1 -> Fw_n.n2 -> D_Fw_n.n1 -> D_Fw_n.n2 -> C_film_n.n1
两种 Boost 均保留每级续流、线圈电阻、ESR、级联二极管和末级返回电阻。

放电与保持
  薄膜电容    C_film_n.n1 -> Winding_n -> DIODE_n -> SW_n.n1
  Boost       C_storage_n.n1 -> Winding_n -> R_coil_n -> D_SCR_n -> SW_n.n1
  Boost 的 DIODE_n 阳极仍接 R_coil_n.n2，阴极仍接下一级储能节点或末级返回电阻。
  SW_n.n2、SW_n.n3 与 Pickup_n.n2 共用节点。两个流控开关的 n4 分别接地。

每级用两个 SW_I4 分别检测门极电流和维持主电流，主回路不串采样电阻。
这样可使两个开关各自的开通阈值都高于关断阈值。ScrPickup 按 0.5 A 开通、0.49 A 释放。
检测开关的导通电阻为 0.6*$V/$Ihold。开通时向主开关的理想检测端提供约 2*$Ihold，
这股辅助电流不经过储能电容和绕组。主开关的 Ion=1.1*$Ihold，Ioff=$Ihold。
脉冲结束后，主电流经过 SW_n.n2 和 n3 之间的连接，继续维持主开关导通。
主电流低于 $Ihold 时关断。串联二极管负责反向阻断。此行为模型不含反向恢复和热效应。

触发与定时
  第一级 Td=$POSon_1，默认 -1000mm，初始已过触发位置。
  第二级起 Td=$POSon_n-$proj_initZ，沿用绝对或归一化初位。
  VPULSE 采用 Type=POS，输出从 0 跳变到 1.2*$V。$POSdur_n 不参与 SCR 定时。
  ScrGateTimer 的 Von=0.8*$V，Voff=(1.2/e)*$V，后者在网表中为 0.44145532940573*$V。
  1 kΩ 和定时电容构成 RC 定时支路。电容数值（nF）等于门极脉冲时长（µs）。
  当电压衰减到阶跃幅度的 1/e 时门极开关断开。
  网表使用 SI 数值。RGate_n = 2*$V-0.001，已扣除 GateSwitch 的 1 mΩ 导通电阻。
  $V 为 390 V 时，位置源为 468 V，RGate_n 为 779.999 Ω。标称门极电流 0.60 A，
  比 0.50 A 触发阈值高 20%。电源变量更名时，SCR 表达式跟随配置中的变量名。

按单向行程使用。脉冲结束前若反向跨回门槛可能截短脉冲，再次过线可能重触发。
瞬态步长影响开关时刻和脉宽。建议每个脉宽至少取 10 到 20 步，缩短步长复核。

可观察的信号
  NodeVoltage(ICTRL_n) 为位置电平，BranchCurrent(VGate_n) 为门极电流。
  用 BranchCurrent(VFw_n) 和 Current(Winding_n) 核对续流。NodeVoltage(IVC_n)
  可观察电容正端对地电压。薄膜电容关闭续流后可能出现反压。Boost 还有级联通道，
  仅看绕组电流不能判断某一级的门极是否已触发。

Python API
  两种 Boost 在 AcceleratorCircuitOptions 中使用 boost_use_scr=True。
  薄膜电容沿用 topology="film_capacitor_scr"，scr_freewheel 仅适用于此拓扑。
  scr_gate_width_us 和 scr_hold_current 对所有 SCR 接法有效。直接调用
  connect_thin_film_scr_stage 时需增加 pickup 和 pickup_ground 参数。
  推荐使用 build_accelerator_external_circuit 完成建模和回写。

实测复现
在已安装 PyAEDT 和 Maxwell 的机器上，从项目根目录执行以下命令。
  python tools/validate_scr_motion.py --version 2026.1
  python tools/validate_scr_motion.py --version 2026.1 --off
  python tools/validate_scr_motion.py --version 2026.1 --fast --width-us 100
  python tools/validate_scr_motion.py --version 2026.1 --boost single --bank-v 390
  python tools/validate_scr_motion.py --version 2026.1 --boost odd-even
--off 仅用于薄膜电容。默认初速 2 m/s，--fast 时为 4 m/s。--bank-v 可选 100 或 390。
仿真步长为 5 µs，薄膜电容算例求解到 550 µs，两种 Boost 算例求解到 460 µs。
每次创建独立的无界面会话，保存含动子和三绕组的 TransientZ 工程、网表与 CSV
至 tools/temp_tools 下的独立目录。可用 --output 指定输出父目录。算例用于验证
触发和续流逻辑，线性磁性动子与负载参数不代表实际装置的精度或性能。

DIODE_Model 参数
----------------
default.ini 的 [diode] 集中配置 model_name、IS、RS、N、EG、XTI、BV、IBV、TNOM。
这些字段名与 AEDT 2024 R2 / PyAEDT 0.25.0 实机 DIODE_Model 属性一致；留空的可选值保留当前 AEDT 元件库默认值。

主要底层 API
------------
- Maxwell2d.create_external_circuit
- MaxwellCircuitComponents.create_component / create_resistor / create_diode / create_gnd
- MaxwellCircuit.export_netlist_from_schematic
- Maxwell2d.edit_external_circuit
- oEditor.GetComponentPinLocation
- MaxwellCircuitComponents.create_wire（底层 oEditor.CreateWire）
- oEditor.Rotate

完整版本历史见 CHANGELOG.txt。


v0.11.1 单路Boost储能支路
------------------------
每级新增 C_storage_n 和 R_ESR_n；二者均放置后执行 1 次 +90° 逆时针 Rotate。
映射表固定：Cap n1=%0、n2=%1；Res n1=%0、n2=%1。旋转一次后 n2 在上、n1 在下。
固定接线：
  Winding_n.n1 -> C_storage_n.n2
  C_storage_n.n1 -> R_ESR_n.n2
  R_ESR_n.n1 -> Ground
其中 n>1 时 Winding_n.n1 与 DIODE_(n-1).n2 已经是同一节点。
C_storage_n.C=$C_n；第 n 级独立使用 `$C_n`。缺失 `$C_n` 默认创建为 1000uF（GUI 可改），已存在变量不覆盖。
C_storage_n.IC=$V；所有级共用 `$V`。缺失 `$V` 默认创建为 0V（GUI 可改），已存在变量不覆盖。
R_ESR_n.R=$ESR_n；缺失变量默认创建为 1mOhm（GUI 可改），已存在变量不覆盖。
储能电容容量不再由 GUI 统一写死；GUI 中的 1000uF 仅作为缺失 `$C_n` 的创建初值。


v0.11.1 Parameter Values 同步
------------------------------
- GUI 按钮“同步 Circuit 全局变量 → Parameter Values”读取已导出的 .sph。
- 先确定 Circuit 实际引用的 `$...` 项目变量，再与 `VariableManager.independent_project_variable_names` 取交集；仅独立项目全局变量以 `参数名 -> 同名变量` 形式传给 `Maxwell2d.edit_external_circuit(parameters=...)`。
- dependent project variable（例如 `$coil_R_n`）明确排除，不会提交。
- 例如 `$C_1` 的 Value 写为 `$C_1`，`$V` 的 Value 写为 `$V`。
- SW_VModel 与 DIODE_Model 的 `DeviceName` 现在显式写成 GUI 指定的共享模型名称，不再保留库默认 `ModelName`。
