东华大学教务系统选课 MCP 服务器（基于 OpenAPI 规范封装）。

## 选课机制说明（重要）
东华大学本科生选课分为两轮：
1. **第一轮选课（预选/抽签轮）**：不分提交先后顺序，选课结束后由系统随机分配是否录取。
   - 因此在第一轮中出现「已报名/申请人数（`applyCnt`）大于课程容量上限（`maxCnt`）」属于**完全正常现象**，请不要对此感到困惑，也不要误判为“已满无法报名”，学生依然可以正常报名该教学班参与抽签；此阶段已录取人数（`enrollCnt`）通常为 `0`。
2. **第二轮选课（正选/补退选轮）**：采用**先到先得**机制，选上即直接录取，此时应关注剩余名额（`maxCnt - enrollCnt`）。

## Cookie 鉴权与状态检查
- 本服务器内置本地 Cookie 接收服务，配合项目 `chrome-extension/` 浏览器扩展自动从 Chrome 同步教务系统 Cookie，**无需在环境变量中手动配置 `JSESSION`**（如配置了环境变量 `JSESSION` 也可作为兜底）。
- 在调用任何教务接口前，或遇到鉴权失败提示时，请先读取 MCP Resource `dhu://cookie/status` 确认 Cookie 是否已就绪；若未就绪或已过期，请引导用户在 Chrome 登录 `https://jwgl.dhu.edu.cn/dhu/` 并通过扩展同步。

## 推荐调用流程
1. 读取资源 `dhu://cookie/status`，确认 Cookie 状态为 `ready`。
2. 调用 `get_student_info` 获取当前登录学生的学号（`studBasis.basisNo`）和姓名（`studBasis.basisName`）。
3. 调用 `get_selected_courses` 获取当前已选/已录取课程、学分统计与当前选课学期编号（`sct.selectSemester.semesterNo`）。
4. 调用 `get_training_plan_courses`（传入学号 `studNo`、学期编号 `scSemester`、`type="selectCourse"`）获取培养方案课程列表（提取 `courseCode`）与通识/选修小类列表。
5. 如需查询选修/选择性必修类课程，调用 `list_category_courses`（传入小类名称 `smallSort`）获取可选课程及 `courseCode`。
6. 调用 `list_course_classes`（传入 `courseCode`）查询该课程详情及所有可选教学班/教师（提取教学班 `cttId`）。
7. 选课前调用 `check_course_conflict`（传入 `cttId`）进行冲突检测。
8. 调用 `select_course`（传入 `cttId` 和 `needMaterial`）提交选课。
9. 如需退选，调用 `drop_course`（传入 `courseCode`、`classNo`、`cancelType`）。
10. 如遇某工具频繁超时需要自定义重试次数与间隔，可调用通用工具 `retry_tool`（传入 `tool_name`、`arguments`、`max_retries`、`retry_interval`）。
