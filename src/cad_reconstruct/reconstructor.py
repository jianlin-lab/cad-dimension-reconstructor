"""把识别到的尺寸图元重构为标准 CAD 块。"""

from __future__ import annotations

import re
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from .errors import ReconstructionError

# 重构器面对的是“已经识别出的候选集合”，不再重新判定几何语义。其职责是把
# 一个候选对应的视觉图元收拢到唯一块定义，并在原布局用块引用替换。实现遵守
# 以下事务不变量：
#
# - 所有源 handle 必须仍存在且存活，防止检测后文档被外部修改造成误删；
# - 一个候选的图元必须位于同一布局，跨模型/图纸空间绝不强行合并；
# - 新块及其全部可视实体统一进入目标层，但坐标、颜色和几何形状不重算；
# - 先完整准备新块和备份，再替换源实体；失败时恢复源实体并删除孤立新块；
# - 同一个 handle 在一轮处理中只消费一次，重叠候选不会重复删除图元；
# - 任一候选失败会记录到摘要，最终是否提交整个文档由 pipeline 统一决定。
#
# ezdxf 没有跨任意实体操作的数据库事务，本模块因此用“准备/提交/补偿”模拟
# 小事务。pipeline 还在更高一层执行全文件事务：摘要含任何错误时不调用 save，
# 即使某些内存候选已成功，也不会把部分重构结果提交到用户目标文件。
#
# 显示属性不能只看实体自己的 DXF 标签。BYLAYER 属性来自实体原图层，BYBLOCK
# 属性又来自外层 INSERT；把实体统一改到绿色 Continuous 目标层前必须解析并固化
# 原有效值。这里遵循以下映射：
#
# - color=256 且无实体 true_color/color_name：固化原有效层 ACI/真彩色；
# - linetype=BYLAYER：固化原有效层线型，BYBLOCK 保持继承；
# - lineweight=-1：固化原有效层线宽，-2(BYBLOCK) 与 -3(DEFAULT)保留语义；
# - transparency 标签缺失：固化原层透明度，显式 BYBLOCK 位字段保持不变；
# - 块定义中 layer 0：以外层 INSERT 的原图层作为有效层上下文。
#
# 这样既满足“重构实体全部进入目标层”，又避免 BYLAYER 红色虚线在迁移后变成
# 目标层绿色实线；BYBLOCK 成员则继续从已经固化的 INSERT 获取同样外观。


@dataclass
class ReconstructionSummary:
    # 汇总对象只描述本轮内存变更；真正的磁盘提交状态以 ProcessingReport.success
    # 为准。保留块名便于验收时在 CAD 中定位每个成功候选。
    reconstructed: int = 0
    skipped: int = 0
    errors: List[str] = field(default_factory=list)
    block_names: List[str] = field(default_factory=list)

    @property
    def reconstructed_count(self) -> int:
        return self.reconstructed

    @property
    def skipped_count(self) -> int:
        return self.skipped


def _option(options: Any, name: str, default: Any) -> Any:
    # 检测器测试会传入轻量兼容对象，故意不要求 options 必须是特定 dataclass。
    # 读取缺失字段时回退默认值，使核心函数也能被第三方 Python 调用方复用。
    return getattr(options, name, default)


def _set_result(result: Any, name: str, value: Any) -> None:
    # 把重构块名/错误回写到检测结果，最终 JSON 就能将识别与重构一一对应。
    # 结果也可能是冻结 dataclass 或第三方只读代理，此类兼容性不应让 CAD 事务
    # 本身失败，因此只吞掉“不可赋值”错误，其他异常仍按正常规则暴露。
    try:
        setattr(result, name, value)
    except (AttributeError, TypeError):
        # 兼容只读结果对象；重构统计仍由 ReconstructionSummary 返回。
        pass


class DimensionReconstructor:
    """在内存文档上执行按候选项隔离的两阶段重构。"""

    def __init__(self, document: Any, options: Any) -> None:
        # 构造时只创建/确认目标层，不扫描或修改源图元。真正的破坏性动作延迟
        # 到 reconstruct_one 的提交阶段，便于调用方在运行前完成检测与审阅。
        self.document = document
        self.options = options
        self.target_layer = str(
            _option(options, "target_layer", "Dim_Reconstruct_Layer")
            or "Dim_Reconstruct_Layer"
        )
        self._consumed_handles: Set[str] = set()
        # consumed 是一轮实例内的幂等保护，不写入 CAD 自定义属性，因此不会
        # 污染交付文件，也不会影响下一次独立处理任务。
        self._ensure_target_layer()

    def _ensure_target_layer(self) -> None:
        # 仅在缺失时建层，已有同名层的可见性、线型等属性均保持不变。
        # 新层使用绿色作为易识别默认色；实体自身的显式颜色仍由 DXF 规则保留。
        try:
            if not self.document.layers.has_entry(self.target_layer):
                self.document.layers.add(name=self.target_layer, color=3)
        except Exception as exc:
            raise ReconstructionError(
                "无法创建目标图层 {!r}：{}".format(self.target_layer, exc)
            ) from exc

    def _entity(self, handle: str) -> Any:
        # handle 是 DXF 文档内的稳定标识。大小写回退兼容不同来源报告；
        # is_alive 检查可识别已经被前一个候选删除、但仍残留在 entitydb 的对象。
        entity = self.document.entitydb.get(str(handle))
        if entity is None:
            entity = self.document.entitydb.get(str(handle).upper())
        if entity is None or not getattr(entity, "is_alive", True):
            return None
        return entity

    @staticmethod
    def _handles(result: Any) -> List[str]:
        # 原生 DIMENSION 常只有一个 source_handle，炸开尺寸则由 source_handles
        # 描述整组图元。兼容字段保证外部检测器仍可调用本重构器。
        handles = getattr(result, "source_handles", None)
        if not handles:
            single = getattr(result, "source_handle", None) or getattr(
                result, "handle", None
            )
            handles = [single] if single else []
        # 保持检测器给出的次序，同时去重。
        # 次序参与块命名，稳定去重可使同一输入重复运行产生可预测的基础名称。
        return list(dict.fromkeys(str(item).upper() for item in handles if item))

    def _unique_block_name(self, result: Any, handles: Sequence[str]) -> str:
        # 名称只使用 CAD 普遍可接受的 ASCII 子集，并包含类型和源 handle，兼顾
        # 人工可读性与追溯性。长度上限给递增后缀留空间，避免超长名称被 CAD
        # 软件截断后与其他块冲突。
        kind = str(
            getattr(result, "kind", None)
            or getattr(result, "classification", None)
            or getattr(result, "source_entity_type", None)
            or "DIM"
        ).upper()
        safe_kind = re.sub(r"[^A-Z0-9_-]+", "_", kind).strip("_")[:24] or "DIM"
        identity = "_".join(handles[:3]) or "NOHANDLE"
        base = "DIM_RECON_{}_{}".format(safe_kind, identity)[:240]
        name = base
        index = 1
        # 不覆盖用户已有块，也不复用先前运行遗留的同名块；每个候选得到独立
        # 定义，后续手工编辑不会意外联动另一个尺寸。
        while self._has_block(name):
            index += 1
            name = "{}_{}".format(base[: 250 - len(str(index))], index)
        return name

    def _has_block(self, name: str) -> bool:
        # 某些损坏图纸的块表查询本身可能抛错，此辅助函数只用于命名/清理判断。
        # 返回 False 并不意味着提交会成功，真正创建块时仍保留精确异常语义。
        try:
            return self.document.blocks.get(name) is not None
        except Exception:
            return False

    def _set_entity_layer(self, entity: Any) -> None:
        # 并非所有 DXF 对象都支持 layer 属性（例如部分控制对象）。能力查询避免
        # 为了统一层而制造非法标签；视觉实体和块边界若支持则全部迁移。
        try:
            if entity.dxf.is_supported("layer"):
                entity.dxf.layer = self.target_layer
        except (AttributeError, TypeError):
            pass

    @staticmethod
    def _appearance_state(entity: Any) -> Dict[str, Tuple[bool, Any]]:
        """快照改层可能固化的实体级显示属性。"""

        # INSERT/ATTRIB 属于原文档对象，事务失败时必须恢复“属性存在性”而不只是
        # 值；缺失 transparency 代表 BYLAYER，与显式透明度 0 的 DXF 语义不同。
        state: Dict[str, Tuple[bool, Any]] = {}
        # 只快照本模块会写入的五类属性；坐标、旋转、缩放、可见性和材质从未修改，
        # 无需扩大补偿面。较小快照也适合含大量 ATTRIB 的块引用。
        dxf = getattr(entity, "dxf", None)
        if dxf is None:
            return state
        for name in ("color", "true_color", "linetype", "lineweight", "transparency"):
            try:
                supported = bool(dxf.is_supported(name))
            except (AttributeError, TypeError):
                supported = False
            if not supported:
                continue
            present = bool(dxf.hasattr(name))
            state[name] = (present, dxf.get(name) if present else None)
        return state

    @staticmethod
    def _restore_appearance(entity: Any, state: Dict[str, Tuple[bool, Any]]) -> None:
        """按快照恢复实体级显示属性及其 BYLAYER 缺省状态。"""

        dxf = getattr(entity, "dxf", None)
        if dxf is None:
            return
        # 先恢复值还是先恢复 layer 对这些显式属性没有影响；调用方会把两者都在
        # 同一 except 补偿段完成，且 pipeline 在补偿异常时仍拒绝保存。
        for name, (present, value) in state.items():
            if present:
                dxf.set(name, value)
            else:
                dxf.discard(name)

    def _freeze_bylayer_appearance(
        self, entity: Any, layer_zero_context: Optional[str] = None
    ) -> None:
        """改到目标层前，把依赖原层的有效显示属性固化到实体。"""

        dxf = getattr(entity, "dxf", None)
        if dxf is None or not dxf.is_supported("layer"):
            return
        original_layer_name = str(dxf.get("layer", "0") or "0")
        # 块定义中 layer 0 是特殊继承层：它随外层 INSERT 所在层显示。克隆已有
        # 块时传入 INSERT 原层，才能把 layer-0/BYLAYER 成员的实际红色、虚线等
        # 外观固化，而不是错误采用图层 0 的白色/Continuous。
        effective_layer_name = (
            str(layer_zero_context)
            if original_layer_name == "0" and layer_zero_context
            else original_layer_name
        )
        try:
            layer = self.document.layers.get(effective_layer_name)
        except Exception:
            # 损坏/外部生成 DXF 可能让实体引用不存在的层。此时没有可恢复的真实
            # 层属性，采用 AutoCAD 常见缺省外观继续重构；绝不能因保真增强功能
            # 让原本可读的图纸整单失败。
            layer = None

        layer_color = int(layer.get_color()) if layer is not None else 7
        layer_linetype = str(layer.dxf.linetype) if layer is not None else "Continuous"
        layer_lineweight = int(layer.dxf.lineweight) if layer is not None else -3
        layer_transparency = float(layer.transparency) if layer is not None else 0.0

        try:
            # true_color/color_name 会覆盖 ACI color；已有实体级真彩色无需按层固化。
            # 对纯 BYLAYER 颜色同时写入原层 ACI，若层有真彩色则也复制 true_color。
            color = int(dxf.get("color", 256)) if dxf.is_supported("color") else 256
            has_explicit_color = bool(
                (dxf.is_supported("true_color") and dxf.hasattr("true_color"))
                or (dxf.is_supported("color_name") and dxf.hasattr("color_name"))
            )
            if color == 256 and not has_explicit_color:
                # ACI 作为传统 CAD/旧版本回退始终写入；若层还有 true_color，则
                # 同时写入并由 DXF 规则优先显示真彩色。
                dxf.set("color", layer_color)
                if (
                    dxf.is_supported("true_color")
                    and layer is not None
                    and layer.dxf.hasattr("true_color")
                ):
                    dxf.set("true_color", layer.dxf.get("true_color"))

            # BYBLOCK 必须保留：块成员继续继承已固化的 INSERT 属性。只把明确的
            # BYLAYER 值替换为原层有效值，避免目标层 Continuous 改变虚线显示。
            if dxf.is_supported("linetype") and str(
                dxf.get("linetype", "BYLAYER")
            ).upper() == "BYLAYER":
                dxf.set("linetype", layer_linetype)

            # -1=BYLAYER，-2=BYBLOCK，-3=DEFAULT。层本身允许 DEFAULT，因此直接
            # 复制层 lineweight 可准确保持绘图/打印粗细语义。
            if dxf.is_supported("lineweight") and int(
                dxf.get("lineweight", -1)
            ) == -1:
                dxf.set("lineweight", layer_lineweight)

            # 实体缺少 transparency 标签才表示 BYLAYER；0x01000000 是 BYBLOCK，
            # 必须原样保留。使用属性 setter 生成合法 DXF 编码而非手写位字段。
            if dxf.is_supported("transparency") and not dxf.hasattr("transparency"):
                entity.transparency = layer_transparency
        except Exception as exc:
            # 对原 INSERT 的调用前已有外观快照，异常会恢复；对块成员复制对象的
            # 调用尚未加入新块，异常只会删除准备中的块，源实体保持不变。
            raise ReconstructionError(
                "固化图层 {!r} 的有效显示属性失败：{}".format(
                    effective_layer_name, exc
                )
            ) from exc

    def _transfer_effective_appearance(self, source: Any, target: Any) -> None:
        """把源图元的有效显示上下文转移到即将改层的新 INSERT。"""

        source_dxf = getattr(source, "dxf", None)
        target_dxf = getattr(target, "dxf", None)
        if source_dxf is None or target_dxf is None:
            return
        try:
            # 先让 INSERT 暂时处于源层，并复制源实体级覆盖。随后复用同一
            # BYLAYER 固化算法，既覆盖“源尺寸按层显示”，也保留显式 ACI/
            # true-color/线型/线宽/透明度。ltscale 不是层属性，但会影响虚线外观。
            source_layer = str(source_dxf.get("layer", "0") or "0")
            target_dxf.layer = source_layer
            for name in (
                "color",
                "true_color",
                "color_name",
                "linetype",
                "lineweight",
                "transparency",
                "ltscale",
            ):
                if not (
                    source_dxf.is_supported(name) and target_dxf.is_supported(name)
                ):
                    continue
                if source_dxf.hasattr(name):
                    target_dxf.set(name, source_dxf.get(name))
                else:
                    target_dxf.discard(name)
            self._freeze_bylayer_appearance(target)
            target_dxf.layer = self.target_layer
        except Exception as exc:
            raise ReconstructionError(
                "转移原尺寸有效显示属性失败：{}".format(exc)
            ) from exc

    def _new_block(self, name: str, base_point: Any = (0, 0, 0)) -> Any:
        # 块定义先以完整基点创建，再填充复制实体。此时源布局尚未变化，任何
        # 填充错误都可以仅删除这个尚未引用的块，实现“准备阶段可回滚”。
        block = self.document.blocks.new(name=name, base_point=base_point)
        # BLOCK/ENDBLK 也归入目标层，避免块编辑器中残留原图层元数据。
        self._set_entity_layer(block.block)
        self._set_entity_layer(block.endblk)
        return block

    def _remove_block(self, name: Optional[str]) -> None:
        # 这是补偿操作，只处理本轮刚创建且尚未正式交付的块。safe=False 允许
        # 删除异常路径中可能短暂存在引用的定义；外层全文件事务仍阻止落盘。
        # 清理错误不能遮蔽导致事务失败的原始异常，所以这里尽最大努力处理。
        if not name:
            return
        try:
            if self._has_block(name):
                self.document.blocks.delete_block(name, safe=False)
        except Exception:
            pass

    @staticmethod
    def _same_layout(entities: Sequence[Any]) -> Any:
        # add_blockref/delete_entity 都必须在明确布局上执行。若候选跨布局，选择
        # 任意一个都会改变另一布局的可见性或所有权，故直接拒绝而非猜测。
        layouts = [entity.get_layout() for entity in entities]
        if not layouts or layouts[0] is None:
            raise ReconstructionError("源图元没有可写布局。")
        if any(layout is not layouts[0] for layout in layouts[1:]):
            raise ReconstructionError("同一尺寸候选跨越多个布局，已跳过以保护图纸。")
        return layouts[0]

    def _populate_block(
        self,
        block: Any,
        entities: Iterable[Any],
        layer_zero_context: Optional[str] = None,
    ) -> int:
        # 使用 entity.copy() 而非把原对象直接移入块：准备阶段保持原布局完整，
        # 并为提交失败后的补偿保留可用源对象。复制也保留几何和大多数 DXF 属性。
        count = 0
        for entity in entities:
            clone = entity.copy()
            # 先按原层/外层 INSERT 层解析 BYLAYER，再改 layer。顺序不可颠倒，
            # 否则读取到的是目标层的绿色/Continuous 而非源图实际外观。
            self._freeze_bylayer_appearance(clone, layer_zero_context)
            # 任务书要求重构内容进入统一层；只改 layer，不重算颜色、线型、坐标、
            # 文本、角度和样条参数，最大限度保持视觉与可编辑性。
            self._set_entity_layer(clone)
            block.add_entity(clone)
            count += 1
        if count == 0:
            raise ReconstructionError("尺寸候选没有可写入块的可视图元。")
        return count

    @staticmethod
    def _entity_key(entity: Any) -> Tuple[str, Any]:
        """返回适合 GROUP 去重/匹配的稳定实体键。"""

        # 已登记实体优先使用 DXF handle；尚未加入布局的新复制对象可能没有 handle，
        # 此时以对象身份区分。handle 统一大写，兼容不同来源的字符串表示。
        handle = str(getattr(getattr(entity, "dxf", None), "handle", "") or "")
        if handle:
            return "handle", handle.upper()
        return "object", id(entity)

    @classmethod
    def _deduplicate_entities(cls, entities: Iterable[Any]) -> List[Any]:
        """按首次出现顺序去除 GROUP 中的重复成员。"""

        # AutoCAD GROUP 不应包含同一实体多次。稳定去重既保留原组成员顺序，
        # 又确保多个被删散件只替换成一个新 INSERT。
        result: List[Any] = []
        seen: Set[Tuple[str, Any]] = set()
        for entity in entities:
            key = cls._entity_key(entity)
            if key in seen:
                continue
            seen.add(key)
            result.append(entity)
        return result

    def _capture_source_groups(
        self, originals: Sequence[Any]
    ) -> List[Tuple[Any, List[Any]]]:
        """在破坏性提交前快照所有引用源图元的 DXF GROUP。"""

        # GROUP 位于 OBJECTS 区，并通过实体 handle 建立持久反应器。若直接删除
        # 组内散件，ezdxf 导出/审计会清除失效成员，最终留下空组或丢失分组语义。
        # 因此提交前必须读取完整成员列表；读取失败时尚未创建 INSERT/删除源实体，
        # 可安全中止当前候选。
        collection = getattr(self.document, "groups", None)
        if collection is None:
            return []
        source_keys = {self._entity_key(entity) for entity in originals}
        snapshots: List[Tuple[Any, List[Any]]] = []
        try:
            # GroupCollection.groups() 是 ezdxf 正式接口；兼容分支仅服务轻量文档
            # 代理。遍历和 list(group) 都在修改前完成，任一异常均安全中止。
            groups_method = getattr(collection, "groups", None)
            groups = groups_method() if callable(groups_method) else (
                item[1] for item in collection
            )
            for group in groups:
                members = list(group)
                if any(self._entity_key(member) in source_keys for member in members):
                    snapshots.append((group, members))
        except Exception as exc:
            raise ReconstructionError("读取源图元 GROUP 关系失败：{}".format(exc)) from exc
        return snapshots

    def _replace_group_members(
        self,
        snapshots: Sequence[Tuple[Any, Sequence[Any]]],
        originals: Sequence[Any],
        replacement: Any,
    ) -> None:
        """用一个新 INSERT 替换各 GROUP 中被删除的全部源成员。"""

        source_keys = {self._entity_key(entity) for entity in originals}
        for group, members in snapshots:
            # 每个组独立构造新列表，绝不在遍历其内部数据时原地修改。第一个源成员
            # 的位置成为 INSERT 位置，因此其余非源成员的相对次序保持稳定。
            updated: List[Any] = []
            replacement_added = False
            for member in members:
                if self._entity_key(member) in source_keys:
                    if not replacement_added:
                        updated.append(replacement)
                        replacement_added = True
                    continue
                updated.append(member)
            # set_data 同时维护 GROUP 与实体的 persistent reactor。不能直接改私有
            # _data，否则 AutoCAD 中虽然暂时可见，保存后组关系可能失效。
            group.set_data(self._deduplicate_entities(updated))

    def _commit_replacement(
        self,
        layout: Any,
        originals: Sequence[Any],
        block_name: str,
        appearance_source: Any = None,
    ) -> Any:
        """先生成新引用再删除源图元；异常时尽最大努力恢复源图元。"""

        # 提交顺序很重要：
        # 1. 复制每个源实体，形成可重新加入布局的补偿数据；
        # 2. 创建指向已完成块定义的新 INSERT；
        # 3. 只有 INSERT 创建成功后才逐个删除源实体；
        # 4. 任何异常先删 INSERT，再补回已删除源实体。
        # 此顺序避免先删除源图后因块引用失败而永久丢失显示内容。
        # GROUP 快照必须早于任何布局修改；组 API 损坏或不可读会在此安全失败。
        # 状态转换可概括为：
        #
        #   原布局/原GROUP -> 新块准备完成 -> 新INSERT加入布局
        #                   -> GROUP切换到INSERT -> 删除源实体 -> 成功
        #
        # 任一箭头失败则逆向恢复实体、GROUP 和 INSERT；更高层仍以“不保存”兜底。
        group_snapshots = self._capture_source_groups(originals)
        new_insert = None
        backups: List[Tuple[Any, Any]] = []
        try:
            for entity in originals:
                backups.append((entity, entity.copy()))
            new_insert = layout.add_blockref(
                block_name, (0.0, 0.0, 0.0), dxfattribs={"layer": self.target_layer}
            )
            # 原生 DIMENSION 的虚拟块可能含 BYBLOCK 成员；新引用若仍按目标层
            # 显示，这些成员会变绿/实线。用原 DIMENSION 作为上下文固化 INSERT，
            # 再回到目标层，BYBLOCK 子实体便继续继承原有效外观。
            if appearance_source is not None:
                self._transfer_effective_appearance(appearance_source, new_insert)
            # GROUP 必须在源实体仍存活时切换成员。ezdxf 删除实体会销毁其 reactors
            # 数据；若先删再调用 group.set_data，清理旧成员时将无法移除组反应器。
            # 新 INSERT 已经位于同一布局，提前切换不会改变视觉提交顺序。
            self._replace_group_members(group_snapshots, originals, new_insert)
            # 块内保存的是 WCS/原布局坐标，原点引用不会改变视觉位置。
            # 原点策略还能避免把炸开尺寸的不同实体误套一次额外旋转或缩放。
            for entity in originals:
                layout.delete_entity(entity)
            return new_insert
        except Exception as exc:
            # 补偿按“先移除新状态、再恢复旧状态”执行。即便某个补偿动作也失败，
            # pipeline 仍会看到 ReconstructionError 并拒绝保存整个内存文档。
            restored: dict = {}
            for original, backup in backups:
                if getattr(original, "is_alive", False):
                    restored[id(original)] = original
                else:
                    try:
                        layout.add_entity(backup)
                        restored[id(original)] = backup
                    except Exception:
                        # 外层全文件事务仍会拒绝保存；继续恢复其他成员可最大化
                        # 调用方在内存中检查/导出诊断时的图纸完整度。
                        continue

            rollback_errors: List[str] = []
            for group, members in group_snapshots:
                try:
                    # 被删除对象不能重新加入 GROUP，因此用实际恢复到布局的 backup
                    # 替换快照中的原对象。非源成员继续使用原身份和原 handle。
                    restored_members = [restored.get(id(member), member) for member in members]
                    group.set_data(self._deduplicate_entities(restored_members))
                except Exception as rollback_exc:
                    rollback_errors.append(str(rollback_exc))
            try:
                if new_insert is not None and getattr(new_insert, "is_alive", False):
                    layout.delete_entity(new_insert)
            except Exception as rollback_exc:
                rollback_errors.append(str(rollback_exc))
            if rollback_errors:
                # 报告同时包含原始提交根因和补偿根因；这不是“部分成功”，pipeline
                # 看到 summary.errors 后绝不会调用 session.save。
                raise ReconstructionError(
                    "提交块替换失败：{}；GROUP/实体回滚不完整：{}".format(
                        exc, "；".join(rollback_errors)
                    )
                ) from exc
            raise ReconstructionError("提交块替换失败：{}".format(exc)) from exc

    def _reconstruct_native(
        self, result: Any, dimension: Any, handles: Sequence[str]
    ) -> str:
        # 原生 DIMENSION 的几何通常藏在匿名块中，直接复制 DIMENSION 仍可能保留
        # 已断开的关联数据。virtual_entities() 提供其当前可见快照，正适合交付为
        # 独立、可编辑的标准块。
        layout = self._same_layout((dimension,))
        name = self._unique_block_name(result, handles)
        try:
            # DIMENSION.virtual_entities() 将匿名标注块展开为视觉等价图元；以
            # WCS 坐标存入基点为原点的块即可保持原图显示位置。
            # 匿名标注块还可能包含 Defpoints POINT：它们是定义/关联控制点，原层
            # 通常不打印。迁到目标层会变成可见、可打印杂点，因此全部过滤；重构
            # 测量点仍完整保留在 DimensionResult 的 JSON metadata 中。
            virtual_entities = [
                entity
                for entity in dimension.virtual_entities()
                if entity.dxftype() != "POINT"
            ]
        except Exception as exc:
            raise ReconstructionError("原生 DIMENSION 虚拟化失败：{}".format(exc)) from exc

        block = None
        try:
            # 准备块 -> 填满可视实体 -> 提交替换。前两步失败时源 DIMENSION
            # 完全未动；第三步失败则由 _commit_replacement 补偿。
            block = self._new_block(name)
            # virtual_entities 中的 layer 0 表示沿用 DIMENSION 所在层，而不是图层0
            # 的白色/Continuous；传入上下文后才能正确固化红色、虚线等有效属性。
            self._populate_block(
                block,
                virtual_entities,
                layer_zero_context=str(dimension.dxf.layer),
            )
            self._commit_replacement(
                layout,
                (dimension,),
                name,
                appearance_source=dimension,
            )
            return name
        except Exception:
            # 删除准备阶段创建的块，防止文档块表出现无人引用的半成品。
            self._remove_block(name if block is not None else None)
            raise

    def _reconstruct_exploded(
        self, result: Any, entities: Sequence[Any], handles: Sequence[str]
    ) -> str:
        # 炸开尺寸没有单一语义实体，检测器已经给出属于同一候选的 handles。
        # 这些实体以当前 WCS 坐标整体复制到原点块，视觉位置不发生二次变换。
        layout = self._same_layout(entities)
        name = self._unique_block_name(result, handles)
        block = None
        try:
            # 与原生路径共用相同准备/提交协议，保证两类识别结果的失败语义一致。
            block = self._new_block(name)
            self._populate_block(block, entities)
            self._commit_replacement(layout, entities, name)
            return name
        except Exception:
            # _commit_replacement 会恢复源实体；这里再清理候选的新块定义。
            self._remove_block(name if block is not None else None)
            raise

    def _clone_insert_block(self, insert: Any, name: str) -> Any:
        # 已有 INSERT 不能直接把共享块定义改层，否则所有引用都会被连带修改。
        # 先克隆专用定义，再让当前引用改指向，隔离对其他块实例的影响。
        source_name = str(insert.dxf.name)
        try:
            source = self.document.blocks.get(source_name)
        except Exception as exc:
            raise ReconstructionError(
                "INSERT 引用的块 {!r} 不存在。".format(source_name)
            ) from exc
        if source is None:
            raise ReconstructionError(
                "INSERT 引用的块 {!r} 不存在。".format(source_name)
            )
        base_point = getattr(source.block.dxf, "base_point", (0, 0, 0))
        # 原块基点参与 INSERT 变换，克隆时必须精确保留；否则即使 insertion、
        # rotation、scale 都不变，最终视觉位置仍会偏移。
        target = None
        try:
            target = self._new_block(name, base_point=base_point)
            # 块定义 layer-0/BYLAYER 成员的有效层来自当前 INSERT 原层；把上下文
            # 传入固化逻辑后，再统一迁移到目标层。
            self._populate_block(
                target, source, layer_zero_context=str(insert.dxf.layer)
            )
            self._copy_block_definition_metadata(source, target)
            return target
        except Exception:
            self._remove_block(name if target is not None else None)
            raise

    @staticmethod
    def _copy_block_definition_metadata(source: Any, target: Any) -> None:
        """复制不涉及身份/所有权的块定义元数据。"""

        try:
            source_block = source.block
            target_block = target.block
            if source_block is None or target_block is None:
                raise ValueError("BLOCK 实体缺失")

            # units/explode/scale 属于 BLOCK_RECORD；通过 BlockLayout 的公开
            # 属性赋值可经过 ezdxf 校验，且不会复制 name/handle/owner 等身份字段。
            target.units = source.units
            target.can_explode = source.can_explode
            target.scale_uniformly = source.scale_uniformly

            # description/flags 属于成对的 BLOCK 起始实体。目标名称和基点分别由
            # _new_block 与调用方控制，这里只复制与定义语义有关的安全标量。
            for key in ("description", "flags"):
                if source_block.dxf.hasattr(key):
                    target_block.dxf.set(key, source_block.dxf.get(key))
                else:
                    target_block.dxf.discard(key)

            # XDATA 在同一文档中把其中的 handle 视为共享资源；深拷贝容器即可
            # 避免源/目标后续互相修改。BLOCK 与 BLOCK_RECORD 都可能携带 XDATA。
            target_block.xdata = deepcopy(source_block.xdata)
            target.block_record.xdata = deepcopy(source.block_record.xdata)

            # 扩展字典则硬拥有 OBJECTS 条目。ezdxf 没有把虚拟字典安全挂到一个
            # 已绑定 BLOCK/BLOCK_RECORD 的公开接口；直接别名或赋值会造成重复
            # owner/handle，因此宁可保留 CAD 结构完整性，也不进行不安全克隆。
        except Exception as exc:
            raise ReconstructionError("复制源块定义元数据失败：{}".format(exc)) from exc

    def _reconstruct_inserts(
        self, result: Any, inserts: Sequence[Any], handles: Sequence[str]
    ) -> str:
        """克隆块定义并改指向，不触碰插入点、旋转、缩放或法向量。"""

        # INSERT 路径与炸开路径不同：源本来就是块引用，无需删除/新建引用。
        # 只克隆定义并切换 name，可天然保留插入点、三轴比例、旋转、OCS 法向量
        # 以及属性实例的位置。目标层同时应用到引用和随附 ATTRIB。
        if not inserts:
            raise ReconstructionError("检测结果标记为 INSERT，但没有有效块引用。")
        self._same_layout(inserts)
        prepared: List[Tuple[Any, str, str]] = []
        created: List[str] = []
        original_state: List[
            Tuple[
                Any,
                str,
                str,
                Dict[str, Tuple[bool, Any]],
                List[Tuple[Any, str, Dict[str, Tuple[bool, Any]]]],
            ]
        ] = []
        try:
            # 第一阶段只准备所有新块；任一克隆失败都不会改动原 INSERT 指向。
            for index, insert in enumerate(inserts, start=1):
                name = self._unique_block_name(result, handles)
                if len(inserts) > 1:
                    name = "{}_{}".format(name[:235], index)
                    while self._has_block(name):
                        name += "_"
                self._clone_insert_block(insert, name)
                created.append(name)
                prepared.append((insert, name, str(insert.dxf.name)))

            # 所有新块准备成功后才改原 INSERT；其几何变换字段完全不变。
            # 在每次修改前保存原块名、原层和属性层，供第二阶段失败时逆序恢复。
            for insert, name, old_name in prepared:
                old_layer = str(getattr(insert.dxf, "layer", "0"))
                attrib_layers = [
                    (
                        attrib,
                        str(getattr(attrib.dxf, "layer", "0")),
                        self._appearance_state(attrib),
                    )
                    for attrib in getattr(insert, "attribs", ())
                ]
                original_state.append(
                    (
                        insert,
                        old_name,
                        old_layer,
                        self._appearance_state(insert),
                        attrib_layers,
                    )
                )
                # 原 INSERT 的 BYLAYER 属性决定块内 BYBLOCK 成员的有效显示。先固化
                # 再改层，可保持成员继承效果；ATTRIB 作为独立可视实体同样处理。
                self._freeze_bylayer_appearance(insert)
                insert.dxf.name = name
                insert.dxf.layer = self.target_layer
                for attrib, _, _ in attrib_layers:
                    # layer-0 ATTRIB 与块成员一样从 INSERT 原层继承有效属性。
                    self._freeze_bylayer_appearance(
                        attrib, layer_zero_context=old_layer
                    )
                    self._set_entity_layer(attrib)
            return created[0]
        except Exception as exc:
            # 逆序回滚与提交顺序相反，适用于多个 INSERT 部分切换成功的场景。
            # 已建立但未交付的克隆块也逆序删除，避免块表残留。
            for (
                insert,
                old_name,
                old_layer,
                insert_appearance,
                attrib_layers,
            ) in reversed(original_state):
                try:
                    insert.dxf.name = old_name
                    insert.dxf.layer = old_layer
                    self._restore_appearance(insert, insert_appearance)
                    for attrib, layer, appearance in attrib_layers:
                        attrib.dxf.layer = layer
                        self._restore_appearance(attrib, appearance)
                except Exception:
                    pass
            for name in reversed(created):
                self._remove_block(name)
            if isinstance(exc, ReconstructionError):
                raise
            raise ReconstructionError("调整 INSERT 块引用失败：{}".format(exc)) from exc

    @staticmethod
    def _is_insert_result(result: Any, entities: Sequence[Any]) -> bool:
        # 优先尊重检测器的显式标记，同时兼容旧字段和纯实体类型推断。只有所有
        # 实体均为 INSERT 时才自动进入块克隆路径，混合集合仍按炸开尺寸处理。
        if bool(getattr(result, "source_is_insert", False)):
            return True
        labels = {
            str(getattr(result, "source_entity_type", "")).upper(),
            str(getattr(result, "source_type", "")).upper(),
        }
        return "INSERT" in labels or "BLOCK" in labels or (
            bool(entities) and all(entity.dxftype() == "INSERT" for entity in entities)
        )

    def reconstruct_one(self, result: Any) -> Optional[str]:
        # 单候选入口先做只读前置校验，再选择三条互斥重构路径：已有 INSERT、
        # 原生 DIMENSION、炸开图元组。handle 消费标记仅在完整成功后写入。
        handles = self._handles(result)
        if not handles:
            raise ReconstructionError("检测结果缺少源图元 handle。")
        if any(handle in self._consumed_handles for handle in handles):
            # 重叠候选若含已消费 handle，整项跳过而非尝试处理剩余子集；处理子集
            # 会产生缺箭头/缺文本的残缺块，也可能重复引用同一尺寸内容。
            return None

        # 必须先把全部 handle 解析为存活实体。缺一项就拒绝处理，避免报告的测量
        # 信息与实际收拢进块的视觉图元不一致。
        entities = [self._entity(handle) for handle in handles]
        missing = [handle for handle, entity in zip(handles, entities) if entity is None]
        if missing:
            raise ReconstructionError("找不到源图元：{}".format(", ".join(missing)))
        valid_entities = [entity for entity in entities if entity is not None]

        if self._is_insert_result(result, valid_entities):
            # 对 INSERT 只传真实块引用，显式标记与实体集合不一致会得到可读错误。
            inserts = [entity for entity in valid_entities if entity.dxftype() == "INSERT"]
            name = self._reconstruct_inserts(result, inserts, handles)
        elif len(valid_entities) == 1 and valid_entities[0].dxftype() == "DIMENSION":
            name = self._reconstruct_native(result, valid_entities[0], handles)
        else:
            name = self._reconstruct_exploded(result, valid_entities, handles)

        self._consumed_handles.update(handles)
        # 回写发生在事务成功之后；JSON 中出现 reconstructed_block 即表示该候选
        # 已完成内存替换，但最终仍需 ProcessingReport.success 确认磁盘提交成功。
        _set_result(result, "reconstructed_block", name)
        return name

    def reconstruct(self, results: Iterable[Any]) -> ReconstructionSummary:
        # 批量入口继续执行后续候选并收集全部错误，便于一次性报告坏图中的所有
        # 问题。它不吞掉失败：summary.errors 将使 pipeline 放弃保存整张图纸。
        summary = ReconstructionSummary()
        minimum = float(_option(self.options, "min_confidence", 0.0) or 0.0)
        orphan_only = bool(_option(self.options, "orphan_only", True))

        for result in results:
            # 最低置信度和 orphan_only 在重构层再次执行，形成防御性边界；即使
            # 外部检测器返回更宽集合，也不会绕过调用方的写入策略。
            confidence = float(getattr(result, "confidence", 1.0) or 0.0)
            is_orphan = bool(getattr(result, "is_orphan", True))
            if confidence < minimum or (orphan_only and not is_orphan):
                summary.skipped += 1
                continue
            try:
                name = self.reconstruct_one(result)
                if name is None:
                    # None 仅表示候选与已成功项重叠，属于可解释跳过而非事务错误。
                    summary.skipped += 1
                else:
                    summary.reconstructed += 1
                    summary.block_names.append(name)
            except Exception as exc:
                # 记录到候选和摘要两处：前者用于逐项诊断，后者驱动全文件不提交。
                message = str(exc)
                _set_result(result, "error", message)
                summary.errors.append(message)
        return summary


def reconstruct_dimensions(
    document: Any, results: Iterable[Any], options: Any
) -> ReconstructionSummary:
    """函数式便捷入口。"""

    # 保持与类接口完全相同的事务语义；不会在这里保存文档或吞掉摘要错误。
    return DimensionReconstructor(document, options).reconstruct(results)


__all__ = [
    "DimensionReconstructor",
    "ReconstructionSummary",
    "reconstruct_dimensions",
]
