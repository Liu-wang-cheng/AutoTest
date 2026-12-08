# 重定位测试（30 点）最终方案

## 一、目标

在机器人当前地图上自动选 30 个房间内点位，逐点：

1. 导航到目标点；
2. 重新加载地图（位姿失效、需要重定位）；
3. 让机器人重定位（先原地定位，原地定不上才探索定位）；
4. 判定「定位是否成功」和「定位点是否有效」，输出报告。

## 测试环境准备（开测自动执行）

- **不修改倾斜阈值**：`task_start_tilt_detect_threshold` /
  `new_task_start_tilt_detect_threshold` 保持机器人原值，**不要**
  `kill app_sweeper2`。反复 kill 会耗尽 `autopack_manager` 的
  `crash_reboot_cnts_left`（默认 5 次），之后应用不再被拉起，任何任务
  都无法执行。倾斜误报用人工/IMU 静态校准处理：把机器人放到平地静止，
  发 APOS 事件 `/ImuImu/SetImuAdjust`。
- **清扫模式**：统一设置 `sweepOnly`（仅扫模式）后再下发清扫任务。
- **电量守卫**：开测前若机器人正在充电/充满/烘干且电量不足 50%，先等
  充到 50%；等待在“结束回充”清理之前执行，避免把低电回充停掉后误判为
  待机直接开测。

## 二、机器人侧关键结论（实测定稿）

1. **导航依赖定位**：机器人位姿无效或处于待重定位状态时，清扫任务会先做重定位，
   定位成功后才导航到目标点；定位失败时任务会回充/结束，不会盲走。
2. **重定位需要雷达点云**：任务运行（雷达在线）时扫描匹配约 7~12 秒完成；
   空闲时雷达停止输出，直接触发 `move_location` 会一直卡在
   `MLS_EXPLORE_LOCATION_WAIT`。因此流程是：到点先清扫 10 秒 → 暂停/停任务
   → **空闲后**做地图操作 → **重新开始清扫**，由清扫任务自身完成重定位。
3. **原生保存当前地图**：`/event/task_manager` `app_sweeper_multi_map_save_map`
   → 打包到 `/userdata/store/maps/<mapID>/map/<mapID>.bkmap`，
   路径注册在 `/userdata/store/maps/maps_info.json`（`bkmapPath`）。
   实测日志：`slam_node_save_bkmap`、`save bkmap ret = 1`、
   `map_manager request save record success`。
4. **删除 + 加载**：
   - `/event/map_manager` `delete_map`（`GetMapInfo` → mapID=0）；
   - `/event/map_manager` `upload_bkmap`
     `{"bkmap_path": <maps_info 里的 bkmapPath>}`；
   - 加载后必须校验 `GetMapInfo.mapID` 回到原图，否则重试/中止。
5. **地图操作时机**：必须在机器人空闲/暂停状态下做；加载时机器人若在
   `work_status_back_charge`，`upload_bkmap` 会被忽略（实测）。
6. **机器人自己的结果日志**：
   - 成功：`SLAM SVM MATCH SUCCESS`、`slam_match_success_ = LIDAR_MATCH_RESULT_SUCCESS`、
     `Done! location_type_[n]`、`MLS_DONE`、`slam_node_location_done`；
   - 失败：`Relocation Unsucess`、`relocation fail`、`Relocation time out`、
     `LIDAR_MATCH_RESULT_FAILED`、`location_failed`。

## 三、单点流程（最终版）

**选点规则（30 点覆盖整张地图）**

- 用栅格图里的房间 id（1..N，与分割图一致）作为实际分区；`0`/`127` 视为
  未知/墙体/外部，不选点。
- 排除 `area_info.json` 的 `forbidAreaValue`（禁区多边形）。
- **每个房间至少 1 个点**，剩余按各房间可用面积比例分配；房间内用最远点采样
  铺开，保证覆盖而不是扎堆。
- 本次地图实测：6 个房间 → 30 点分布约 5/5/5/4/3/8，全部避开禁区和墙体。

1. **定位前置检查**
   - 读 `/MapData/GetSlamPose`，位姿有效（`Result=true` 且不是重定位复位值 0,0）才进入导航。
   - **只有「位姿不为 0」还不够**：重定位中途的复位值可能≈0，必须确认机器人完成过一次
     真正的重定位（日志 `relocation success` / `Done! location_type_*`，或
     `need_relocation` 已清零），否则 10 秒清扫期间会再次触发重定位、位姿被复位。
   - 位姿无效：先执行「恢复定位」——回充（`start_find_charger`），等机器人到桩并
     完成重定位（`work_status_charging` / `full_charging`）后再继续。
   - 这是硬前提：导航本身要定位成功才会走（用户 2026-11-30 确认）。

2. **到点导航**
   - 机器人必须在空闲状态；在桩上时先下桩（清扫→暂停→停止→等空闲）。
   - 底盘切 `CARRIER_WORK_NORMAL`，SSH `pidof app_sweeper2` 取进程号。
   - 下发到点导航统一为**划区清扫**（不再用 `move_target`）：
     `SetAreaInfo`（0.3m 见方小区域，`NAV_SIDE_MM=300`）+ `StartAreaClean`，
     机器人原生任务会自动下桩/导航。
   - 到点判据：`move_area` 导航节点完成 / `navigator_arrive_target_area`
     事件，位姿偏差 ≤ 0.3m；不设导航超时（一直等到达，由故障/不可达/用户
     停止中止）。
   - 到点后继续「暂停 → 等清扫路径 → 清扫 10 秒 → 保存/重载地图」流程。
   - 单点最多 3 次导航；连续 3 次到点失败 → 该点「区域不可达」，换下一个点；
     连续 3 次故障（含只在状态里出现的故障）→ 写报告并结束整轮测试。
   - 测试前自动把原图备份到 `/userdata/autotest/original_map/<mapID>.bkmap`；
     活动地图为空/丢失、或切到临时/其它地图时，点位开始前自动重载原图。

3. **到点后先清扫 10 秒**，然后暂停并让机器人回到空闲：
   - `/event/task_manager` `pause_clean_task`；
   - 再 `stop_clean`，`_wait_idle` 等到 `work_status_idle`（地图操作必须在空闲做）。

4. **原生保存当前地图**：`/event/task_manager` `app_sweeper_multi_map_save_map`。
   - 机器人打包到 `/userdata/store/maps/<mapID>/map/<mapID>.bkmap`；
   - 从 `/userdata/store/maps/maps_info.json` 读该 mapId 的 `bkmapPath`；
   - 实测日志：`slam_node_save_bkmap`、`save bkmap ret = 1`、
     `map_manager request save record success`。

5. **直接加载刚保存的 bkmap（不再删除当前地图）**：
   `/event/map_manager` `upload_bkmap` `{"bkmap_path": <maps_info 的 bkmapPath>}`。
   - 实测 `upload_bkmap` 本身就会 `need_relocation=1` 并触发重定位；
   - `delete_map` 会在 `maps_info.json` 里新建一张空图（`mapId=0`），
     占用设备 3~5 张的地图名额，所以流程**不再调用 delete_map**；
   - 加载后校验 `GetMapInfo.mapID` 回到原图（≤20 秒），失败重试/中止；
   - 加载时机器人若在 `work_status_back_charge` 会被忽略，先停任务等空闲。

6. **重新开始清扫** → 机器人先重定位再清扫（这就是原厂清洁任务的重定位路径）。
   - 实测日志：`clean_relocation`、`MLS_EXPLORE_MAP → MLS_EXPLORE_LOCATION`、
     `move_location_new.cpp:194 Done! location_type_[n]`、
     `clean_node.cpp:719 relocation success`。
   - 不需要工具再发 move_location / slam_node_location。

7. **等待机器人结果（不设工具侧超时）**
   - 成功：`relocation success` / `SLAM SVM MATCH SUCCESS` /
     `Done! location_type_[n]` / `MLS_DONE`；
   - 失败：`MLS_FAIL` / `Relocation Unsucess` / `relocation fail` /
     `Relocation time out` / `location_failed`。

8. **判定（双判据 + 清扫路径校验）**
   - 日志成功 **且** 地图未被重建（mapID + 地图指纹一致）。
   - **重定位成功后，机器人必须重新进入清扫路径（zigzag）并实际清扫 10 秒**
     （转场不计时）；超时 180 秒未进入清扫路径，或开始清扫时位姿离目标点
     超过 2 m，判失败。
   - **原地定位**（重定位期间相对基准位姿位移 ≤ 0.3m）：定位成功位姿与
     目标点的偏移需 ≤ 界面「位姿容差」（默认 0.2m）。到点导航（划区清扫）
     已把机器人送到目标点（≤0.3m），不再用 1.5×1.5m 区域判精度。
   - **探索定位**（位移 > 0.3m）：固件会驱动机器人移动去找特征，实测可达
     5~13m；报告「定位移动距离」列记录的是**定位阶段机器人实际移动的最大
     距离**（每秒采样相对基准位姿的最大直线距离，**只统计到匹配成功的
     那一刻**，之后的 `MLS_EXPLORE_GO_BACK` 回位、去清扫目标点的转场都不
     计入），**不作为失败判据**；终点相对基准的净位移另存 `endpoint_dev`
     供追溯。精度需结合现场观察（是否在目标区域正常清扫）确认。
   - 暂停前位姿若被复位成 0（重定位中途），退回用「到点位姿」作基准。
   - 定位方式：重定位期间相对基准位姿的位移 > 0.3m → 探索定位，否则原地定位。
   - 报告记录「导航点偏移」：定位成功瞬间位姿与目标点的距离。
     原地定位时用界面「位姿容差」（默认 0.2m）判定是否合格；探索定位只记录
     偏移，不作为失败判据（定位期间机器人会主动走远找特征）。
   - 首点与其余点走完全相同的重定位流程（存图/重载/清扫/判定），
     不再有“首点只验证导航到达”的特例。
   - **区域不可达**：到点导航连续 3 次失败，或重定位阶段收到
     `clean_cannot_arrive`，都自动换一个未用过的点位按同一序号重测；
     换点后地图标记同步更新。通过率 = 通过 /（通过 + 失败），不含跳过。

9. **收尾**：停清扫、停导航节点（`navigator_stop`），等空闲，再走下一点。

**失败恢复（用户确认）**：收到定位失败（`MLS_FAIL`/`relocation fail` 等）后：

- 暂停/停止机器 → 重新加载旧地图（`maps_info` 里该 mapId 的 `bkmapPath`）；
- 确认 `GetMapInfo.mapID` 回到原图；
- 再开始下一个点位（不要留在错误地图/失位状态上继续）。

**地图数量保护**：每次保存后读 `maps_info.json`，当前 mapId 应有且只有一条，
总数不应增长；设备一般只允许 3~5 张，接近上限时优先覆盖已注册路径，
不要新增条目。

**第 1 个点特殊**：只做「导航到目标点 + 定位成功」，到达即算第一次，不做
加载/重定位；第 2 个点开始按上面 3~9 执行。

8. **失败恢复**（重要）
   - 重定位失败会使机器人位姿失效，后续点无法导航（导航依赖定位）。
   - 自动回充（`start_find_charger`），等到桩/定位恢复后继续下一个点；
     回充恢复失败则结束测试，结束原因写「机器人失去定位，无法继续」。

## 四、报告输出

- Markdown + Excel 两份，版式与续航/自动化报告一致。
- 汇总：通过 / 失败 / 跳过 / 通过率。
- 明细列：序号、目标坐标(mm)、定位开始、定位耗时、定位方式（原地/探索）、
  定位结果、匹配率、定位移动距离、失败原因。
- 页面右侧地图标注点位序号，结果用颜色区分（成功绿/失败红/跳过黄）。

## 五、实机注意事项

1. 每点重载地图都会复位位姿；**必须在本点重定位成功后才能导航下一点**。
2. 不要「停清扫 → 等空闲 → 重载 → 重定位」，这是之前卡死的根因。
3. 多次重载/建图后 SLAM 状态可能残留，正式跑测前建议 `reboot -f` 重启，
   并先在桩上完成一次重定位。
4. 重定位无工具侧超时；停止按钮会发 `navigator_stop` 并结束当前点。

## 六、AP 原厂 RelocationTask 用例实际流程（2026-11-30 明文对照）

桌面导出的 `RelocationTaskTest.py`（78 行）实际只做一件事：

1. 机器人不是 idle → `StartTotalClean()`（先让它离开桩/动起来）；
2. 等状态进入 `work_status_explore_map` 或 `work_status_total_clean`；
3. `StartFindCharger()` → 最多等 360 秒，看是否进入
   `work_status_charging` / `work_status_full_charging`；
4. 通过 SSH 拉 `/userdata/run/record.tar.gz` 到 `TestRepots/`，解压后重新打成
   `record_find.tar.gz`。

**要点**：

- AP 用例**没有显式重定位命令**，它验证的是「回充过程中的重定位」：
  `StartFindCharger` 会走 `go_back_station_relocation` → `move_location`
  （`cleanresume=true`，先原地、失败再探索），能回充成功即视为重定位成功。
- AP 用例**不重载地图**、不按点位测试；判定就是 360 秒内能否充电。
- 这解释了为什么我们之前用「到点后重载 + move_location(cleanresume=false)」
  不稳定：原厂走的是回充任务里的 `cleanresume=true` 路径。

**对我们的可借鉴点**：

- 若每点重载后仍无法稳定触发，可改用原厂同款路径：到点后 `start_find_charger`
  触发回充重定位，**日志出现定位成功后立刻停止回充任务**（在它开回桩之前），
  机器人就停在当前点且已完成定位，再走下一点。
- 判定仍用本文第三节的双判据；AP 的「360 秒内充电」可作为回充兜底判据。

