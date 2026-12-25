---
name: academic-document-style
description: 为 Word（DOCX）、PDF、Excel（XLSX）、PowerPoint（PPTX）及其他专业文档提供默认的学术化编写、排版与视觉布局规范。用于创建、编辑、重新排版论文、技术报告、学习资料、实验报告、试卷、数据表格、学术汇报及含图片、图表、SVG、公式的文档。与对应官方文档 Skill 协同使用；用户明确指定的格式与模板优先。
---

# Academic Document Style

为文档生成任务提供专业、清晰、严谨且适合阅读与打印的默认风格。

## 执行原则

1. 先理解用户实际任务、文档用途、目标读者、输出格式和明确的排版要求。
2. 使用对应官方文档 Skill 完成文件生成、编辑、转换、渲染和结构校验；将本 Skill 作为默认文档风格与排版指导，而不是替代官方文档 Skill，补充编写构造器与确定性版式检查。
3. 用户指定的格式、上传模板、学校或出版机构规范优先于本 Skill 的默认样式。
4. 根据文档用途选择合理结构，不要求所有文档都具有完整论文结构。
5. 质量在编写时建立：先定内容结构与版式容量，再用构造器生成正确结构，不靠生成后逐页视觉检查兜底。
6. 保证内容准确、逻辑清晰、文件完整、布局可读，并避免装饰性冗余。
7. 不编造引用、数据、公式、图示内容或验证结果。

## 参考文件选择

所有专业文档生成任务先读取：

- [通用文档规范](references/general.md)

根据输出格式按需读取：

- Word：参见 [DOCX 编写规范](references/docx.md)。
- PDF：参见 [PDF 编写规范](references/pdf.md)。
- Excel：参见 [XLSX 编写规范](references/xlsx.md)。
- PowerPoint：参见 [PPTX 编写规范](references/pptx.md)。

当文档包含图片、数据图表、流程图、架构图、SVG、公式或复杂视觉内容时，额外读取：

- [图形与视觉布局规范](references/figures.md)。

不要无条件加载无关格式的参考文件。

生成同时包含多个文件格式的产物时，分别读取有关规范。

Markdown 等文本型文档使用通用内容组织规范，不强制应用固定纸张、字体和分页属性。

## 编写构造器与确定性校验

以下脚本位于本 Skill 的 `scripts/` 目录；Shell 中可用 `$SKILLS_DIR/academic-document-style/scripts/` 访问。

### 编写构造器

新建标准文档优先用构造器生成一致的样式和版式，编辑已有文件、套用复杂用户模板或需要构造器未覆盖的能力时使用对应官方 Skill。构造器不新增依赖，底层复用官方 Skill 已预装的 `docx`、`pptxgenjs` 与项目 Python 环境中的 `openpyxl`、`reportlab`。

- `docx_kit.cjs`：`createDocument` 统一 A4 页框、命名样式和页码，`writeDocument` 写入文件；`heading`、`paragraph`、`table`、`toc`、`caption`、`pageBreak` 生成原生结构；`table` 自动把列宽总和限制在版心内并重复表头；`figure` 等比缩放并绑定题注。`bullets` 与 `figure` 返回段落数组，用展开语法放入 `children`。
- `pptx_kit.cjs`：`createPresentation` 固定 16:9 安全区，`writePresentation` 写入文件；`addTitleSlide`、`addSectionSlide`、`addContentSlide`、`addTableSlide`、`addFigureSlide` 使用统一主题并预检文本/表格容量。容量超限抛出 `LayoutError`，应拆页或精简内容，不得靠缩小字号硬塞。
- `xlsx_kit.py`：`new_workbook`、`add_table_sheet`、`write_workbook` 统一表头、数字格式、列宽估算、冻结窗格与打印设置；公式由官方 `scripts/recalc.py` 校验。
- `pdf_kit.py`：`build_styles`、`paragraph`、`bullets`、`table`、`image`、`build_pdf` 提供 A4 页框、中文字体嵌入与可重复表头的表格；复杂 PDF 继续使用官方 PDF Skill。

Node 脚本从 `$SKILLS_DIR` 加载构造器，例如 `require(process.env.SKILLS_DIR + "/academic-document-style/scripts/docx_kit.cjs")`；Python 脚本把 `$SKILLS_DIR/academic-document-style/scripts` 加入 `sys.path`。模板/用户格式与默认样式冲突时覆盖构造器传入的样式参数，不修改构造器源码。

### 确定性检查

先运行对应官方 Skill 的结构检查（DOCX/PPTX 的 `scripts/office/validate.py`，XLSX 的 `scripts/recalc.py`），再把 DOCX/PPTX 用官方 `scripts/office/soffice.py` 转为 PDF，并运行：

```bash
python "$SKILLS_DIR/academic-document-style/scripts/check_layout.py" output/report.docx .temp/report.pdf
```

PDF 产物直接运行 `check_layout.py`。脚本检查超宽表格/图片、越界形状与字形、过小字号、空页、替换字符和文本行重叠；`error` 必须修复，`warning` 按实际版式判断。它不调用模型，与视觉质量检查互不替代。

## 工作流程

1. **明确交付契约**：整理产物格式、读者/用途、必须覆盖的内容、数据/引用来源、格式/模板限制与验收方式；复杂任务写入 todo。
2. **读取规范**：读取本 Skill 相关参考与对应官方文档 Skill；用户模板优先。
3. **内容结构**：先确定章节/幻灯片/工作表、关键论点/数据、图表表格与引用，再进入版式实现；内容超出版面时拆分结构，不压缩字号。
4. **编写生成**：新建标准文档优先调用构造器；在生成代码里固定页面、样式、列宽、图片比例与分页属性。构造器报容量错误时修改内容/布局，不绕过检查。
5. **确定性校验**：运行官方结构/公式检查与 `check_layout.py`，根据定位到的具体问题在内容、数据或生成代码中修复；修改后只重跑受影响检查，直到无阻断错误。
6. **视觉审核（按需）**：需要判断审美、可读性或确定性工具无法判断的视觉质量时，可多次调用 `review`，单轮最多同时 5 个并发，不设总次数上限；发现真实问题回到源头修复，不把逐页渲染审核作为默认验收。
7. **交付核对**：逐项核对交付契约与最终文件，说明验证结果；无法验证的项目如实说明限制。

不存在“必须调用 review 多少次”或“必须检查所有页面图片”的固定流程；必要的是内容准确、结构正确、确定性校验通过，以及真实未解决问题的修复。`review` 不设总次数上限，单轮最多同时 5 个并发；官方参考 Skill 中如仍有固定调用次数建议，本项目不将其作为次数上限，按实际视觉质量需要调用。
