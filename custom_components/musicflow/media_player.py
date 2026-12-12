"""MusicFlow media_player 平台。

每个"可控 peer"对应一个实体:
  - `dlna:<deviceId>` → 一台 DLNA 渲染器
  - `airplay:<deviceId>` → 一台 AirPlay 设备
  - `sendspin:<clientId>` → 一个 Sendspin 客户端
  - `group:<groupId>` → 一个播放器组

`local:<userId>`(Web 客户端本地播放)不建实体 —— 它的音频跑在浏览器 Howl 里,
后端只存队列元数据,HA 发命令过去不会有声音。

所有控制都走 `/rest/api/v1/peers/:peerId/*`,内容点播走 `/rest/api/v1/play`,
队列构造/mime 推断/封面回退全在后端,集成侧不重复实现。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from typing import Any

import voluptuous as vol

from homeassistant.components.media_player import (
    BrowseMedia,
    MediaPlayerEnqueue,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
    RepeatMode,
    SearchMedia,
    SearchMediaQuery,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    config_validation as cv,
    device_registry as dr,
    entity_platform,
    entity_registry as er,
)
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util, slugify

from .api import MusicFlowError
from .browse_media import build_browse_media, build_search_results, parse_media_id
from .seek_utils import SEEK_GUARD_SECONDS, clamp_seek_target
from .const import (
    ATTR_CONTENT_ID,
    ATTR_CONTENT_TYPE,
    ATTR_ENQUEUE,
    ATTR_LIKED,
    ATTR_PLAY_MODE,
    ATTR_PLAYLIST_ID,
    ATTR_SONG_IDS,
    ATTR_SONG_ID,
    ATTR_START_INDEX,
    DOMAIN,
    MEDIA_URI_PREFIX,
    PEER_KIND_AIRPLAY,
    PEER_KIND_DLNA,
    PEER_KIND_GROUP,
    PEER_KIND_SENDSPIN,
    PEER_KIND_LOCAL,
    PLAY_MODES,
    PLAYABLE_TYPES,
    SERVICE_ADD_TO_PLAYLIST,
    SERVICE_CLEAR_QUEUE,
    SERVICE_LIKE_TRACK,
    SERVICE_PLAY_CONTENT,
    SERVICE_SET_PLAY_MODE,
    TRANSFER_SEEK_DELAY,
)
from .coordinator import MusicFlowCoordinator, PeerState

_LOGGER = logging.getLogger(__name__)

# 后端 DeviceStatus.state(AVTransport CurrentTransportState)→ HA 状态
STATE_MAP: dict[str, MediaPlayerState] = {
    "PLAYING": MediaPlayerState.PLAYING,
    "PAUSED_PLAYBACK": MediaPlayerState.PAUSED,
    "PAUSED_RECORDING": MediaPlayerState.PAUSED,
    "TRANSITIONING": MediaPlayerState.BUFFERING,
    "STOPPED": MediaPlayerState.IDLE,
    "NO_MEDIA_PRESENT": MediaPlayerState.IDLE,
    # 后端 PlaybackState 枚举(组状态可能直接给这个)
    "PAUSED": MediaPlayerState.PAUSED,
    "BUFFERING": MediaPlayerState.BUFFERING,
    "IDLE": MediaPlayerState.IDLE,
}

# playMode ↔ HA repeat/shuffle
PLAY_MODE_TO_REPEAT = {
    "order": RepeatMode.OFF,
    "shuffle": RepeatMode.OFF,
    "one": RepeatMode.ONE,
    "all": RepeatMode.ALL,
}

SUPPORTED_FEATURES = (
    MediaPlayerEntityFeature.PLAY
    | MediaPlayerEntityFeature.PAUSE
    | MediaPlayerEntityFeature.STOP
    | MediaPlayerEntityFeature.NEXT_TRACK
    | MediaPlayerEntityFeature.PREVIOUS_TRACK
    | MediaPlayerEntityFeature.SEEK
    | MediaPlayerEntityFeature.VOLUME_SET
    | MediaPlayerEntityFeature.VOLUME_STEP
    | MediaPlayerEntityFeature.VOLUME_MUTE
    | MediaPlayerEntityFeature.PLAY_MEDIA
    | MediaPlayerEntityFeature.BROWSE_MEDIA
    | MediaPlayerEntityFeature.MEDIA_ENQUEUE
    | MediaPlayerEntityFeature.MEDIA_ANNOUNCE
    | MediaPlayerEntityFeature.REPEAT_SET
    | MediaPlayerEntityFeature.SHUFFLE_SET
    | MediaPlayerEntityFeature.CLEAR_PLAYLIST
    | MediaPlayerEntityFeature.SELECT_SOURCE
    | MediaPlayerEntityFeature.TURN_ON
    | MediaPlayerEntityFeature.TURN_OFF
)

# SEARCH_MEDIA 是 HA 2025.5 才加进 MediaPlayerEntityFeature 的成员;本集成声明的最低
# 核心版本已是 2025.5,理论上必然存在,这里仍按存在性叠加以求稳健(缺失时搜索框不
# 出现,但 async_search_media 仍然无害)。
_SEARCH_MEDIA_FEATURE = getattr(MediaPlayerEntityFeature, "SEARCH_MEDIA", None)
if _SEARCH_MEDIA_FEATURE is not None:
    SUPPORTED_FEATURES |= _SEARCH_MEDIA_FEATURE


# ==================== 实体剪枝的恢复窗口 ====================
#
# `/v1/peers` 在后端重启 / 短暂断链时会瞬时为空或缺少部分 peer。若立刻剪掉实体,
# HA 会在实体**重新注册**时回放该 entity 的上次状态 —— 对 media_player 就是
# `volume_level`。2026-10-21 真机现场:MusicFlow 容器重启约 1s 后,
# UA=HomeAssistant/2026.10.2 aiohttp/3.14.5 对 `airplay:<HiVi>` 发了一次
# `POST /v1/peers/airplay:<id>/volume {volume: 20}`,把设备音量从 48 打回 20,
# 用户观感就是"重启容器后所有播放器被强制成 20"。
#
# 为什么用"窗口"而不是"永不剪":peer 被用户隐藏/删除时仍要清理实体,否则
# 它们会永远占着 HA 的实体注册表。窗口取 120s:容器重启通常 10~25s 内 peer
# 全部回归,窗口内不剪 = 实体不销毁重建 = HA 不回放音量;真删除的 peer 过了
# 窗口照样会被剪掉。
PRUNE_AFTER_S = 120.0


def _monotonic() -> float:
    """可测试的时钟(单测 monkeypatch 它来快进恢复窗口)。"""
    return time.monotonic()


@callback
def _migrate_duplicated_prefix_entity_ids(
    hass: HomeAssistant, entry: ConfigEntry
) -> None:
    """纠正 v2.1.5 生成的重复前缀 entity_id。

    v2.1.5 用 suggested_object_id 加 mf_ 前缀,但新版 HA 把它当 object_id_base
    再拼上 device name,得到 `quan_wu_mf_quan_wu` 这种结果。这里只改「entity_id
    结尾正好等于 object_id_base、且 object_id_base 以 mf_ 开头」的条目:前缀段
    必然是 device name 的 slug,不是用户自己起的名字,误伤面为零。
    """
    registry = er.async_get(hass)
    for ent in er.async_entries_for_config_entry(registry, entry.entry_id):
        if ent.domain != "media_player":
            continue
        base = getattr(ent, "object_id_base", None) or ""
        if not base.startswith("mf_"):
            continue
        object_id = ent.entity_id.split(".", 1)[-1]
        if object_id == base or not object_id.endswith(base):
            continue
        prefix = object_id[: -len(base)].rstrip("_")
        # 前缀必须是 device name 的 slug,才认定是 bug 拼出来的;
        # 用户自己改过的名字不动。
        device = dr.async_get(hass).async_get(ent.device_id) if ent.device_id else None
        if not prefix or device is None:
            continue
        device_name = device.name_by_user or device.name or ""
        if slugify(device_name) != prefix:
            continue
        new_entity_id = f"{ent.domain}.{base}"
        if registry.async_get(new_entity_id) is not None:
            continue
        try:
            registry.async_update_entity(ent.entity_id, new_entity_id=new_entity_id)
            _LOGGER.info("entity_id %s -> %s", ent.entity_id, new_entity_id)
        except (HomeAssistantError, ValueError) as err:
            _LOGGER.warning("迁移 entity_id %s 失败: %s", ent.entity_id, err)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """建立实体,并按后端 peer 集合(以 /v1/peers 为准)做增删剪枝。

    后端隐藏/移除某 peer 后 /v1/peers 不再返回它,coordinator 也会同步把它从
    self.peers 里清掉(WS 与轮询均已按 /v1/peers 过滤)。这里监听 coordinator,
    一旦某个已建实体的 peer 从集合里消失,就把它从 HA 移除(剪枝);peer 重新出现
    (比如解除隐藏)时会再次补建。
    """
    coordinator: MusicFlowCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: dict[str, MusicFlowMediaPlayer] = {}
    # peer 离场计时(单调钟秒):剪枝前的恢复窗口起点,见 PRUNE_AFTER_S。
    missing_since: dict[str, float] = {}

    @callback
    def _async_sync_peers() -> None:
        # 当前 /v1/peers(经 coordinator 聚合后)的可控 peer 集合
        current = {peer.peer_id for peer in coordinator.controllable_peers()}
        now = _monotonic()

        # 0) 已回归的 peer 清掉离场计时
        for pid in list(missing_since):
            if pid in current:
                missing_since.pop(pid, None)

        # 1) 已消失(隐藏/删除)的 peer -> **熬过恢复窗口**才移除对应 HA 实体。
        #    后端本轮不可达(重启/断网窗口)时整轮不剪 —— 这是"重启后音量被
        #    强制回放"的直接触发条件,详见 PRUNE_AFTER_S 上方的现场记录。
        vanished: list[str] = []
        for pid in entities:
            if pid in current:
                continue
            if not coordinator.last_update_success:
                continue
            since = missing_since.setdefault(pid, now)
            if now - since >= PRUNE_AFTER_S:
                vanished.append(pid)
        for pid in vanished:
            missing_since.pop(pid, None)
            entity = entities.pop(pid)
            # 尚未完成注册的实体没有 entity_id,async_remove 会失败,跳过即可
            if entity.entity_id is None:
                continue
            hass.async_create_task(entity.async_remove())

        # 2) 新出现 / 恢复显示的 peer -> 补建实体
        new_entities = [
            MusicFlowMediaPlayer(coordinator, entry, pid)
            for pid in current
            if pid not in entities
        ]
        for emp in new_entities:
            entities[emp.peer_id] = emp
        if new_entities:
            async_add_entities(new_entities)

    # 先纠正 v2.1.5 留下的重复前缀 id,再注册实体(unique_id 不变,注册会复用
    # 已迁移的 entity_id,不会重新生成)。
    _migrate_duplicated_prefix_entity_ids(hass, entry)
    _async_sync_peers()
    entry.async_on_unload(coordinator.async_add_listener(_async_sync_peers))

    # ---- 自定义服务(暴露后端特有能力:按内容类型点播 / 播放模式 / 清空队列)----
    platform = entity_platform.async_get_current_platform()
    platform.async_register_entity_service(
        SERVICE_PLAY_CONTENT,
        {
            vol.Required(ATTR_CONTENT_TYPE): vol.In(PLAYABLE_TYPES),
            vol.Required(ATTR_CONTENT_ID): cv.string,
            vol.Optional(ATTR_SONG_ID): cv.string,
            vol.Optional(ATTR_START_INDEX, default=0): vol.Coerce(int),
            vol.Optional(ATTR_PLAY_MODE): vol.In(PLAY_MODES),
            vol.Optional(ATTR_ENQUEUE, default=False): cv.boolean,
        },
        "async_play_content",
    )
    platform.async_register_entity_service(
        SERVICE_SET_PLAY_MODE,
        {vol.Required(ATTR_PLAY_MODE): vol.In(PLAY_MODES)},
        "async_apply_play_mode",
    )
    platform.async_register_entity_service(
        SERVICE_CLEAR_QUEUE, {}, "async_clear_playlist"
    )
    platform.async_register_entity_service(
        SERVICE_LIKE_TRACK,
        {vol.Optional(ATTR_LIKED): cv.boolean},
        "async_like_track",
    )
    platform.async_register_entity_service(
        SERVICE_ADD_TO_PLAYLIST,
        {
            vol.Required(ATTR_PLAYLIST_ID): cv.string,
            vol.Optional(ATTR_SONG_IDS): vol.All(cv.ensure_list, [cv.string]),
        },
        "async_add_to_playlist",
    )


class MusicFlowMediaPlayer(CoordinatorEntity[MusicFlowCoordinator], MediaPlayerEntity):
    """一个 MusicFlow peer 的播放器实体。"""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_media_content_type = MediaType.MUSIC
    _attr_supported_features = SUPPORTED_FEATURES
    # 封面由 HA 服务端代拉后再喂给前端(见 async_get_media_image)。
    # 直链方案只在浏览器和 MusicFlow 同网段时才成立,从公网/Nabu Casa 访问 HA 时
    # 客户端够不着内网地址,封面就会空 —— 走代理可以两种场景通吃。
    _attr_media_image_remotely_accessible = False

    def __init__(
        self,
        coordinator: MusicFlowCoordinator,
        entry: ConfigEntry,
        peer_id: str,
    ) -> None:
        super().__init__(coordinator)
        self.peer_id = peer_id
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_{peer_id}"
        # entity_id 必须由集成直接指定,不能走 suggested_object_id:
        # 新版 HA 把 suggested_object_id 当成 object_id_base,而 object_id_base
        # 在 has_entity_name=True 时会被拼上 device name,实测得到
        # media_player.quan_wu_mf_quan_wu(设备名"全屋"被重复了一次)。
        # 直接设置 entity_id 才会走 entity_platform 的
        # internal_integration_suggested_object_id 分支 —— 那条路径不带设备名前缀。
        # 显示名不受影响:has_entity_name=True 且 _attr_name=None,仍由 device name 决定。
        peer = self._peer
        base = peer.name if peer and peer.name else peer_id
        slug = slugify(base) or slugify(peer_id) or "player"
        self.entity_id = f"media_player.mf_{slug}"
        # DLNA 渲染器没有真正的电源开关,turn_off 用"软关机"表达:
        # 停止播放 + 状态显示 OFF,设备再次出声时自动解除(见 _handle_coordinator_update)
        self._soft_off = False

    # ==================== 基础信息 ====================
    @property
    def _peer(self) -> PeerState | None:
        return self.coordinator.get_peer(self.peer_id)

    @property
    def _status(self) -> dict[str, Any]:
        peer = self._peer
        return peer.status if peer else {}

    @property
    def _control_peer_id(self) -> str:
        """传输控制实际下发到哪个 peer。

        设备一旦入组,音频就由组队列驱动(组并发向每个成员 cast 同一首歌)。此时
        对着单台成员发 pause/next 只会让它和组播脱节,所以统一转发给组 —— 与
        Sonos / HA 的分组语义一致:控制任一成员即控制整组。想单独控制请先退组。
        """
        peer = self._peer
        if peer is None or peer.kind == PEER_KIND_GROUP:
            return self.peer_id
        group_id = self.coordinator.primary_group_of_device(peer.raw_id)
        return f"{PEER_KIND_GROUP}:{group_id}" if group_id else self.peer_id

    @property
    def _control_peer(self) -> PeerState | None:
        return self.coordinator.get_peer(self._control_peer_id)

    @property
    def _queue(self) -> dict[str, Any]:
        peer = self._peer
        if peer is None:
            return {}
        if peer.queue.get("items"):
            return peer.queue
        # 入组后队列挂在组 peer 上,成员设备自己的队列是空的
        control = self._control_peer
        if control is not None and control is not peer:
            return control.queue
        return peer.queue

    @property
    def device_info(self) -> DeviceInfo:
        peer = self._peer
        is_group = peer is not None and peer.kind == PEER_KIND_GROUP
        is_airplay = peer is not None and peer.kind == PEER_KIND_AIRPLAY
        is_sendspin = peer is not None and peer.kind == PEER_KIND_SENDSPIN
        is_local = peer is not None and peer.kind == PEER_KIND_LOCAL
        if is_local:
            plat = (peer.platform or "").lower()
            model = f"MusicFlow 客户端 ({plat})" if plat else "MusicFlow 客户端"
        elif is_group:
            model = "播放器组"
        elif is_airplay:
            model = "AirPlay 播放器"
        elif is_sendspin:
            model = "Sendspin 播放器"
        else:
            model = "DLNA 渲染器"
        return DeviceInfo(
            identifiers={(DOMAIN, f"{self._entry.entry_id}:{self.peer_id}")},
            name=peer.name if peer else self.peer_id,
            manufacturer="MusicFlow",
            model=model,
            via_device=(DOMAIN, self._entry.entry_id),
        )

    @property
    def available(self) -> bool:
        peer = self._peer
        return bool(peer and peer.available) and self.coordinator.last_update_success

    # ==================== 播放状态 ====================
    @callback
    def _handle_coordinator_update(self) -> None:
        # 设备又出声了(比如有人从 MusicFlow Web 端点了播),软关机自动失效,
        # 否则 HA 会一直显示 OFF 而喇叭在响。
        if self._soft_off:
            raw = str(self._status.get("state") or "").upper()
            if raw in ("PLAYING", "TRANSITIONING"):
                self._soft_off = False
        super()._handle_coordinator_update()

    @property
    def state(self) -> MediaPlayerState:
        peer = self._peer
        if peer is None or not peer.available:
            return MediaPlayerState.OFF
        if self._soft_off:
            return MediaPlayerState.OFF
        raw = str(self._status.get("state") or "").upper()
        mapped = STATE_MAP.get(raw)
        if mapped is not None:
            return mapped
        # 没拿到传输状态时,用队列是否活跃兜个底
        if self._queue.get("isActive"):
            return MediaPlayerState.PLAYING
        return MediaPlayerState.IDLE

    @property
    def volume_level(self) -> float | None:
        volume = self._status.get("volume")
        if isinstance(volume, (int, float)):
            return max(0.0, min(1.0, volume / 100))
        return None

    @property
    def is_volume_muted(self) -> bool | None:
        """静音状态。后端把它当成独立于音量的 RenderingControl 状态量。"""
        muted = self._status.get("muted")
        return bool(muted) if isinstance(muted, bool) else None

    @property
    def media_position(self) -> int | None:
        # 走 PeerState.media_position:换歌时归零 + 钳制,符合 HA 标准(进度不跨歌累加)。
        peer = self._peer
        return peer.media_position if peer else None

    @property
    def media_position_updated_at(self):
        peer = self._peer
        return peer.status_updated_at if peer else None

    @property
    def media_duration(self) -> int | None:
        duration = self._status.get("duration")
        if isinstance(duration, (int, float)) and duration > 0:
            return int(duration)
        item = self._current_item
        item_duration = item.get("duration") if item else None
        return int(item_duration) if isinstance(item_duration, (int, float)) and item_duration > 0 else None

    @property
    def _current_item(self) -> dict[str, Any] | None:
        peer = self._peer
        if peer is None:
            return None
        item = peer.current_item
        if item:
            return item
        # 入组的成员设备自己没有队列,曲目信息取组队列的当前项
        control = self._control_peer
        if control is not None and control is not peer:
            return control.current_item
        return None

    @property
    def media_title(self) -> str | None:
        item = self._current_item
        return item.get("title") if item else None

    @property
    def media_artist(self) -> str | None:
        item = self._current_item
        return item.get("artist") if item else None

    @property
    def media_album_name(self) -> str | None:
        item = self._current_item
        return item.get("album") if item else None

    @property
    def media_album_artist(self) -> str | None:
        """专辑艺术家。合辑里它和曲目艺术家不同,缺省时退化成曲目艺术家。"""
        item = self._current_item
        if not item:
            return None
        return item.get("albumArtist") or item.get("artist")

    @property
    def media_track(self) -> int | None:
        item = self._current_item
        track = item.get("track") if item else None
        if isinstance(track, (int, float)) and track > 0:
            return int(track)
        return None

    @property
    def media_content_id(self) -> str | None:
        item = self._current_item
        song_id = item.get("songId") if item else None
        return f"{MEDIA_URI_PREFIX}song/{song_id}" if song_id else None

    @property
    def media_image_url(self) -> str | None:
        item = self._current_item
        if not item:
            return None
        return self.coordinator.client.cover_url(item.get("coverArt"))

    async def async_get_media_image(self) -> tuple[bytes | None, str | None]:
        """由 HA 服务端代拉封面。

        `media_image_remotely_accessible = False` 时 HA 会调这里拿字节流,再通过
        `/api/media_player_proxy/<entity_id>` 发给前端 —— 公网访问 HA 也能看到封面。
        默认实现用的是 HA 自己的会话,这里换成带 Bearer 的客户端,顺带兼容以后
        封面端点收紧鉴权的情况。
        """
        url = self.media_image_url
        if not url:
            return None, None
        return await self.coordinator.client.async_fetch_image(url)

    @property
    def shuffle(self) -> bool:
        return self._queue.get("playMode") == "shuffle"

    @property
    def repeat(self) -> RepeatMode:
        return PLAY_MODE_TO_REPEAT.get(self._queue.get("playMode", "order"), RepeatMode.OFF)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        peer = self._peer
        queue = self._queue
        items = queue.get("items") or []
        # 大队列下 WS 只推摘要(items=[]+total),queue_size 用 total 兜底。
        queue_size = queue.get("total") or len(items)
        item = self._current_item
        song_id = str(item.get("songId")) if item and item.get("songId") else None
        return {
            "peer_id": self.peer_id,
            "peer_kind": peer.kind if peer else None,
            "play_mode": queue.get("playMode"),
            "queue_size": queue_size,
            "queue_position": queue.get("currentIndex"),
            "websocket_connected": self.coordinator.ws_connected,
            # 入组后传输控制会转发到组,把实际落点暴露出来便于排查
            "control_peer_id": self._control_peer_id,
            # 播放控件用:当前曲目 id 与是否已收藏(卡片心形按钮 / 自动化)
            "song_id": song_id,
            "liked": bool(song_id and song_id in self.coordinator.starred),
        }

    # ==================== 传输控制 ====================
    async def _call(self, coro) -> None:
        """统一包一层:后端错误翻译成 HA 能展示的异常,并请求一次状态对齐。"""
        try:
            await coro
        except MusicFlowError as err:
            raise HomeAssistantError(str(err)) from err
        await self.coordinator.async_request_refresh()

    async def async_media_play(self) -> None:
        self._soft_off = False
        await self._call(self.coordinator.client.async_play(self._control_peer_id))

    async def async_media_pause(self) -> None:
        await self._call(self.coordinator.client.async_pause(self._control_peer_id))

    async def async_media_stop(self) -> None:
        await self._call(self.coordinator.client.async_stop(self._control_peer_id))

    async def async_media_next_track(self) -> None:
        await self._call(self.coordinator.client.async_next(self._control_peer_id))

    async def async_media_previous_track(self) -> None:
        await self._call(self.coordinator.client.async_previous(self._control_peer_id))

    async def async_media_seek(self, position: float) -> None:
        # 越界钳制:拖到 99-100% 四舍五入超 duration 会让 DLNA 拒收/跳开头。
        # NaN/非法输入直接丢弃（纯函数 seek_utils.clamp_seek_target，CI 单测锁定）。
        target = clamp_seek_target(position, self.media_duration)
        if target is None:
            _LOGGER.debug(
                "[seek] %s 丢弃非法目标 position=%r duration=%r",
                self._control_peer_id,
                position,
                self.media_duration,
            )
            return
        control = self._control_peer or self._peer
        _LOGGER.debug(
            "[seek] %s 收到 position=%.2f duration=%s 钳制后=%.2f peer_state=%s",
            self._control_peer_id,
            float(position),
            self.media_duration,
            target,
            str((control.status.get("state") if control is not None else None) or "-").upper(),
        )
        # 先起播再 seek:STOPPED/IDLE/TRANSITIONING 下发 Seek 会被部分渲染器静默
        # 丢弃(「拖后不播」)。PAUSED 允许直接 Seek(保持暂停,不拉起播放);
        # PLAYING 直接 Seek;其余状态先 play 并等到 PLAYING/PAUSED(5s 超时后仍下发,不卡用户)。
        if control is not None:
            raw_state = str((control.status.get("state") or "")).upper()
            if raw_state not in ("PLAYING", "STARTED", "PAUSED", "PAUSED_PLAYBACK", "PAUSED_RECORDING"):
                # STOPPED/IDLE 直接下发 Seek 会被渲染器静默丢弃 —— 这里先起播。
                # 若用户拖动后设备没响,先看这一行有没有出现;出现了却仍无声,
                # 说明是起播慢/设备真卡,而不是 seek 被丢。
                _LOGGER.debug("[seek] %s 状态 %s 不可直接 seek → 先起播再等就绪", self._control_peer_id, raw_state)
                try:
                    await self.coordinator.client.async_play(control.peer_id)
                except MusicFlowError as err:
                    raise HomeAssistantError(str(err)) from err
                for _ in range(10):
                    await asyncio.sleep(0.5)
                    await self.coordinator.async_request_refresh()
                    control = self._control_peer or self._peer
                    if control is None:
                        break
                    raw_state = str((control.status.get("state") or "")).upper()
                    if raw_state in ("PLAYING", "STARTED", "PAUSED", "PAUSED_PLAYBACK", "PAUSED_RECORDING"):
                        break
                _LOGGER.debug("[seek] %s 起播等待结束 state=%s", self._control_peer_id, raw_state or "-")
        # 乐观双写:控制打组、显示读单机,两边都置 guard,避免刷新读回旧值把进度拽回去。
        # _call 随后会 refresh,guard 会过滤掉 seek 前采样的旧位置上报。
        guard_until = dt_util.utcnow() + timedelta(seconds=SEEK_GUARD_SECONDS)
        seen: set[int] = set()
        for peer in (control, self._peer):
            if peer is None or id(peer) in seen:
                continue
            seen.add(id(peer))
            peer.seek_target = target
            peer.seek_guard_until = guard_until
            peer.status["position"] = target
            peer.status_updated_at = guard_until - timedelta(seconds=8)
        # debug:乐观写与保护窗是「进度不跳回」的关键机制 —— 若拖动后进度确实跳回,
        # 大概率是本行 guard 没置上(peer 为 None)、或窗口太短被过期后旧上报覆盖。
        _LOGGER.debug(
            "[seek] %s 下发 target=%.2f guard=%.1fs 乐观 peer=%d 控制目标=%s",
            self._control_peer_id,
            target,
            SEEK_GUARD_SECONDS,
            len(seen),
            self._control_peer_id,
        )
        await self._call(self.coordinator.client.async_seek(self._control_peer_id, target))
        _LOGGER.debug("[seek] %s 下发完成 target=%.2f", self._control_peer_id, target)

    async def async_set_volume_level(self, volume: float) -> None:
        # 音量按实体本身走:组实体调全组,成员实体单独调自己那只喇叭
        await self._call(
            self.coordinator.client.async_set_volume(self.peer_id, round(volume * 100))
        )

    async def async_volume_up(self) -> None:
        current = self.volume_level
        await self.async_set_volume_level(min(1.0, (current if current is not None else 0.0) + 0.05))

    async def async_volume_down(self) -> None:
        current = self.volume_level
        await self.async_set_volume_level(max(0.0, (current if current is not None else 0.0) - 0.05))

    async def async_mute_volume(self, mute: bool) -> None:
        """静音 / 取消静音。

        走 RenderingControl 的 SetMute,不动 Volume —— 取消静音后设备自己恢复原
        音量,所以这里既不需要记旧音量,也不会和用户在设备上的物理调节打架。
        """
        await self._call(self.coordinator.client.async_set_mute(self.peer_id, mute))

    async def async_turn_off(self) -> None:
        """关闭:停止播放并清空播放列表。

        等价于服务器上"清空该播放器的队列"——停掉当前曲目后,把队列整个
        清空(用户点关闭就是想让这台设备彻底安静、队列不再保留)。先 stop
        再 clear:stop 会先冻结队列自动推进(tracker),避免 STOPPED 事件
        被误判成"这首放完了"而去播下一首。DLNA 渲染器没有标准电源开关,
        因此没有真实断电,再次播放时队列是干净的。
        """
        self._soft_off = True
        self.async_write_ha_state()
        await self._call(self.coordinator.client.async_stop(self._control_peer_id))
        await self._call(self.coordinator.client.async_clear_queue(self._control_peer_id))

    async def async_turn_on(self) -> None:
        self._soft_off = False
        self.async_write_ha_state()
        await self.coordinator.async_request_refresh()

    async def async_clear_playlist(self) -> None:
        await self._call(self.coordinator.client.async_clear_queue(self._control_peer_id))

    async def async_like_track(self, liked: bool | None = None) -> None:
        """喜欢 / 取消喜欢当前曲目(心形按钮)。不传 liked 则切换。"""
        item = self._current_item
        song_id = str(item.get("songId")) if item and item.get("songId") else None
        if not song_id:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_current_song"
            )
        should_like = liked if liked is not None else song_id not in self.coordinator.starred
        try:
            if should_like:
                await self.coordinator.client.async_star([song_id])
            else:
                await self.coordinator.client.async_unstar([song_id])
        except MusicFlowError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="update_like_failed", translation_placeholders={"error": str(err)}
            ) from err
        await self.coordinator.async_request_refresh()

    async def async_add_to_playlist(
        self, playlist_id: str, song_ids: list[str] | None = None
    ) -> None:
        """把当前曲目(或指定曲目)追加到歌单。"""
        item = self._current_item
        cur = str(item.get("songId")) if item and item.get("songId") else None
        targets = song_ids or ([cur] if cur else [])
        if not targets:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_current_song_for_playlist"
            )
        try:
            await self.coordinator.client.async_add_to_playlist(playlist_id, targets)
        except MusicFlowError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="add_to_playlist_failed", translation_placeholders={"error": str(err)}
            ) from err
        await self.coordinator.async_request_refresh()

    async def async_set_shuffle(self, shuffle: bool) -> None:
        await self.async_apply_play_mode("shuffle" if shuffle else "order")

    async def async_set_repeat(self, repeat: RepeatMode) -> None:
        mode = {RepeatMode.ONE: "one", RepeatMode.ALL: "all"}.get(repeat, "order")
        await self.async_apply_play_mode(mode)

    async def async_apply_play_mode(self, play_mode: str) -> None:
        """设置队列播放模式(order / one / all / shuffle)。"""
        await self._call(
            self.coordinator.client.async_set_play_mode(self._control_peer_id, play_mode)
        )

    # ==================== 内容播放 ====================
    async def async_play_media(
        self,
        media_type: str,
        media_id: str,
        enqueue: MediaPlayerEnqueue | None = None,
        announce: bool | None = None,
        **kwargs: Any,
    ) -> None:
        """处理来自媒体浏览器 / play_media 服务的点播请求。"""
        if announce:
            # TTS 播报。走到这里时 HA 已经把 media-source://tts/... 解析成了一个
            # 它自己托管的绝对 URL,直接丢给后端 announce 编排:保存现场 → 播报 →
            # 播完自动回到原曲原进度。
            extra = kwargs.get("extra") or {}
            volume = extra.get("volume") if isinstance(extra, dict) else None
            if volume is None:
                volume = kwargs.get("volume")
            await self._call(
                self.coordinator.client.async_announce(
                    self._control_peer_id,
                    media_id,
                    volume=int(volume) if isinstance(volume, (int, float)) else None,
                )
            )
            return

        content_type, content_id = self._resolve_content(media_type, media_id)
        await self.async_play_content(
            content_type=content_type,
            content_id=content_id,
            enqueue=enqueue in (MediaPlayerEnqueue.ADD, MediaPlayerEnqueue.NEXT),
        )

    def _resolve_content(self, media_type: str, media_id: str) -> tuple[str, str]:
        """把 HA 传来的 (type, id) 归一成后端 `/v1/play` 认识的 (type, id)。"""
        if media_id.startswith(MEDIA_URI_PREFIX):
            kind, value = parse_media_id(media_id)
            # 浏览器里"播放某个目录"时,kind 就是内容类型
            if kind in PLAYABLE_TYPES and value:
                return kind, value
            if kind == "track" and value:
                return "song", value
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unsupported_media", translation_placeholders={"media_id": media_id}
            )

        # 直接调用 media_player.play_media 时:media_content_type 决定类型
        normalized = {"track": "song", "music": "song"}.get(media_type, media_type)
        if normalized in PLAYABLE_TYPES:
            return normalized, media_id
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="unsupported_media_type",
            translation_placeholders={
            "media_type": media_type,
            "available": ", ".join(PLAYABLE_TYPES),
            },
        )

    async def async_play_content(
        self,
        content_type: str,
        content_id: str,
        start_index: int = 0,
        play_mode: str | None = None,
        enqueue: bool = False,
        song_id: str | None = None,
    ) -> None:
        """`musicflow.play_content` 服务实现,也是 play_media 的落点。

        [song_id] 为身份起点(推荐):在内容解析出的队列里按身份定位,
        与两侧排序无关;未命中后端返 404。未给则退回 [start_index] 行号语义。
        """
        self._soft_off = False
        await self._call(
            self.coordinator.client.async_play_content(
                self._control_peer_id,
                content_type,
                content_id,
                song_id=song_id,
                start_index=start_index,
                play_mode=play_mode,
                enqueue=enqueue,
            )
        )

    # ==================== 播放转移(SELECT_SOURCE)====================
    @property
    def source(self) -> str | None:
        """当前音频落点。转移播放后这里会指向新的播放器。"""
        peer = self._peer
        return peer.name if peer else None

    @property
    def source_list(self) -> list[str]:
        """可作为转移目标的播放器。选中另一个即把当前队列和进度整体搬过去。"""
        names: list[str] = []
        for peer in self.coordinator.controllable_peers():
            if peer.available and peer.name not in names:
                names.append(peer.name)
        return names

    async def async_select_source(self, source: str) -> None:
        peer = self._peer
        if peer is not None and source == peer.name:
            return
        target = next(
            (
                p
                for p in self.coordinator.controllable_peers()
                if p.available and p.name == source
            ),
            None,
        )
        if target is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_available_player", translation_placeholders={"player": source}
            )
        snapshot = await self._playback_snapshot()
        if snapshot is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="no_transferable_queue"
            )
        await self._transfer_playback(
            target.peer_id, snapshot, source_peer_id=self._control_peer_id, stop_source=True
        )
        await self.coordinator.async_request_refresh()

    async def _playback_snapshot(self) -> dict[str, Any] | None:
        """把"现在在放什么、放到哪了"打个包,用于转移到别的播放器。

        大队列下 WS 只推摘要(items=[]),这里经 REST 分页把完整队列捞回来,
        保证播放转移在几千首的队列上依然可用。
        """
        queue = self._queue
        items = queue.get("items") or []
        total = queue.get("total") or len(items)
        if not items and total > 0:
            items = []
            fetched = 0
            try:
                while fetched < total:
                    page = await self.coordinator.client.async_get_peer_queue(
                        self._control_peer_id, offset=fetched, size=200
                    )
                    batch = page.get("items") or []
                    if not batch:
                        break
                    items.extend(batch)
                    fetched += len(batch)
                total = page.get("total") or len(items)
            except Exception as err:  # noqa: BLE001 - 转移失败要有明确提示
                raise HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="fetch_queue_failed", translation_placeholders={"error": str(err)}
                ) from err
        if not items:
            return None
        index = queue.get("currentIndex")
        return {
            "items": items,
            "index": index if isinstance(index, int) and index >= 0 else 0,
            "position": self.media_position or 0,
            "playing": self.state == MediaPlayerState.PLAYING,
        }

    async def _transfer_playback(
        self,
        target_peer_id: str,
        snapshot: dict[str, Any],
        *,
        source_peer_id: str | None = None,
        stop_source: bool = False,
    ) -> None:
        """把一份播放快照灌到目标 peer 并对齐进度。

        QueueItem 是后端自产自销的结构,原样搬过去即可 —— 集成侧不需要知道这批
        歌当初是从哪个歌单/专辑点出来的。
        """
        client = self.coordinator.client
        try:
            if source_peer_id and source_peer_id != target_peer_id:
                # 先把源队列摘掉:否则源 peer 的 PlaybackTracker 还盯着这台设备,
                # 目标端一 cast 新 URI 就会被它当成"切歌"而抢控制权。
                await client.async_clear_queue(source_peer_id)
                if stop_source:
                    await client.async_stop(source_peer_id)
            await client.async_queue_play(
                target_peer_id, snapshot["items"], snapshot["index"]
            )
            position = snapshot.get("position") or 0
            if position > 1:
                # 设备要先起播才吃得下 seek(同后端 announce 恢复现场的处理)
                await asyncio.sleep(TRANSFER_SEEK_DELAY)
                await client.async_seek(target_peer_id, position)
            if not snapshot.get("playing"):
                await client.async_pause(target_peer_id)
        except MusicFlowError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="transfer_failed", translation_placeholders={"error": str(err)}
            ) from err

    # ==================== 媒体浏览 ====================
    def _thumbnail(
        self, content_type: str, content_id: str, cover_art: str | None
    ) -> str | None:
        """浏览列表里的封面统一走 HA 的 media_player_proxy。

        直链只在浏览器和 MusicFlow 同网段时才拉得到;代理之后由 HA 服务端回源,
        公网访问也能出图(HA 还会顺带缓存)。
        """
        if not cover_art:
            return None
        return self.get_browse_image_url(
            content_type, content_id, media_image_id=str(cover_art)
        )

    async def async_get_browse_image(
        self,
        media_content_type: str | None = None,
        media_content_id: str | None = None,
        media_image_id: str | None = None,
    ) -> tuple[bytes | None, str | None]:
        """media_player_proxy 的回源实现:按 coverArt id 去 MusicFlow 取图。"""
        url = self.coordinator.client.cover_url(media_image_id)
        if not url:
            return None, None
        return await self.coordinator.client.async_fetch_image(url)

    async def async_browse_media(
        self,
        media_content_type: str | None = None,
        media_content_id: str | None = None,
    ) -> BrowseMedia:
        try:
            return await build_browse_media(
                self.coordinator.client, media_content_id, thumb=self._thumbnail
            )
        except MusicFlowError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="browse_failed", translation_placeholders={"error": str(err)}
            ) from err

    async def async_search_media(
        self, query: SearchMediaQuery, *args, **kwargs
    ) -> SearchMedia:
        """HA 媒体浏览器搜索栏的落点:歌单/专辑/艺术家/歌曲统一搜索。

        2025.5+ 协议:HA 以 `query=SearchMediaQuery(...)` 关键字调用,要求返回
        `SearchMedia(result=[...BrowseMedia])`。旧的 str 形式仅作防御保留。
        """
        search_query = query.search_query if not isinstance(query, str) else query
        try:
            return await build_search_results(
                self.coordinator.client, search_query, 50, thumb=self._thumbnail
            )
        except MusicFlowError as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="search_failed", translation_placeholders={"error": str(err)}
            ) from err
