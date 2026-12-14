from pathlib import Path
from types import SimpleNamespace

from bot.utils.feed_media import canonical_generation_result_url

ROOT = Path(__file__).resolve().parents[1]
PERFORMANCE_CSS = ROOT / "webapp" / "src" / "styles" / "performance.css"
FEED_SOURCE = ROOT / "webapp" / "src" / "features" / "feed-screen.tsx"
WEBAPP_API = ROOT / "webapp" / "src" / "lib" / "api.ts"
TELEGRAM_SOURCE = ROOT / "webapp" / "src" / "lib" / "telegram.ts"
WEBAPP_BOOTSTRAP = ROOT / "webapp" / "src" / "bootstrap.tsx"
VIDEO_STABILIZER = ROOT / "webapp" / "src" / "lib" / "feed-video-stabilizer.ts"
API_BOOTSTRAP = ROOT / "api" / "__init__.py"
KLING_VISIBILITY = ROOT / "api" / "kling_motion_visibility.py"
START_HANDLER = ROOT / "bot" / "handlers" / "start.py"


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_mounted_feed_cards_are_not_browser_virtualized() -> None:
    css = read(PERFORMANCE_CSS)
    feed = read(FEED_SOURCE)

    # React already bounds the feed DOM, so WebKit content skipping must stay off.
    assert "const WORK_RENDER_BATCH = 30" in feed
    assert "content-visibility: visible !important" in css
    assert "contain-intrinsic-size: none !important" in css


def test_infinite_feed_uses_stable_grid_instead_of_balanced_columns() -> None:
    css = read(PERFORMANCE_CSS)

    assert "columns: auto !important" in css
    assert "display: grid !important" in css
    assert "grid-template-columns: repeat(2, minmax(0, 1fr))" in css
    assert "grid-template-columns: repeat(3, minmax(0, 1fr))" in css
    assert "grid-template-columns: repeat(4, minmax(0, 1fr))" in css
    assert "perspective: none !important" in css


def test_ios_feed_avoids_expensive_scroll_compositor_effects() -> None:
    css = read(PERFORMANCE_CSS)

    assert ".backdrop-blur," in css
    assert "backdrop-filter: none !important" in css
    assert "-webkit-backdrop-filter: none !important" in css
    assert "animation: none !important" in css
    assert ".apix-feed-media img" in css
    assert ".apix-feed-media video" in css
    assert "transition: none !important" in css
    assert "transform: none !important" in css


def test_feed_media_filters_do_not_dead_end_on_a_tiny_server_page() -> None:
    api = read(WEBAPP_API)
    feed = read(FEED_SOURCE)

    # Photo/video filters are applied after the API response, so the first fetch
    # is broad and an empty local filter keeps backfilling while more data exists.
    assert "export const FEED_PAGE_SIZE = 96" in api
    assert 'workFilter === "all"' in feed
    assert "visibleItems.length > 0" in feed
    assert "!hasMore" in feed
    assert "!onLoadMore" in feed
    assert "onLoadMore();" in feed
    assert "Ищем работы по фильтру…" in feed


def test_shared_feed_link_prefers_fresh_query_target_over_stale_webview_storage() -> None:
    telegram = read(TELEGRAM_SOURCE)

    assert 'const DIRECT_START_TARGETS = ["feed", "remix", "prompt", "trend", "task", "profile"]' in telegram
    assert "directStartTargetFromUrl(current)" in telegram
    assert "directStartTargetFromUrl(early)" in telegram
    assert "return `${kind}_${value}`" in telegram
    assert telegram.index("directStartTargetFromUrl(current)") < telegram.index("storedValue(START_PARAM_STORAGE_KEY)")


def test_shared_feed_link_hydrates_the_exact_generation_before_rendering_feed() -> None:
    api = read(WEBAPP_API)

    assert "parseStartTarget(readStartParam())" in api
    assert 'startTarget?.kind === "feed"' in api
    assert "const requestedFeedId = Number(startTarget.value)" in api
    assert "await this.getPublicFeedItem(requestedFeedId, signal)" in api
    assert "this.request<unknown>(`/feed/${id}`, {}, signal)" in api
    assert "feed = [exactItem, ...feed.filter((item) => item.id !== exactItem.id)]" in api
    assert "feed = [alreadyLoaded, ...feed.filter((item) => item.id !== requestedFeedId)]" in api


def test_telegram_feed_deeplink_uses_same_canonical_video_as_miniapp_feed() -> None:
    generation = SimpleNamespace(
        result_url="https://cdn.example/legacy-other-video.mp4",
        result_urls='["https://cdn.example/correct-feed-video.mp4"]',
    )

    assert canonical_generation_result_url(generation) == "https://cdn.example/correct-feed-video.mp4"

    start = read(START_HANDLER)
    repair = "await repair_generation_primary_result_url(session, generation)"
    render = "await show_feed_card_by_id(message=message, session=session, gen_id=start_payload.target_id)"
    assert repair in start
    assert render in start
    assert start.index(repair) < start.index(render)


def test_telegram_webview_video_tiles_prime_a_real_frame_near_viewport() -> None:
    bootstrap = read(WEBAPP_BOOTSTRAP)
    stabilizer = read(VIDEO_STABILIZER)

    assert "installFeedVideoStabilizer" in bootstrap
    assert 'video[preload="metadata"]:not([controls])' in stabilizer
    assert 'rootMargin: "720px 0px"' in stabilizer
    assert 'video.preload = "auto"' in stabilizer
    assert "video.currentTime = target" in stabilizer


def test_kling_30_motion_is_self_healed_before_video_catalog_reads() -> None:
    bootstrap = read(API_BOOTSTRAP)
    visibility = read(KLING_VISIBILITY)

    assert "install_kling_motion_visibility(repository)" in bootstrap
    assert 'KLING_30_MOTION = "kling-3.0/motion-control"' in visibility
    assert 'resolution="720p"' in visibility
    assert 'resolution="1080p"' in visibility
    assert "row.is_active = True" in visibility


def test_infinite_feed_load_more_preserves_already_rendered_cards() -> None:
    app = read(ROOT / "webapp" / "src" / "app" / "App.tsx")

    assert "function mergeFeedPage(current: FeedItem[], incoming: FeedItem[])" in app
    assert "...current.map((item) => incomingById.get(item.id) || item)" in app
    assert "...incoming.filter((item) => !currentIds.has(item.id))" in app
    assert "feed: mergeFeedPage(current.feed, feed)" in app


def test_feed_sources_keep_recent_and_top_as_distinct_backend_queries() -> None:
    miniapp = read(ROOT / "api" / "miniapp_routes.py")
    web = read(ROOT / "api" / "web" / "feed.py")

    for source in (miniapp, web):
        assert 'source == "top_day"' in source
        assert 'source == "top"' in source
        assert "repo.get_top_day_generations" in source
        assert "repo.get_top_generations" in source
        assert "repo.get_feed_generations" in source


def test_my_feed_uses_dedicated_server_query_instead_of_filtering_loaded_public_slice() -> None:
    feed = read(FEED_SOURCE)
    routes = read(ROOT / "api" / "miniapp_routes.py")

    assert "const MY_FEED_FETCH_LIMIT = 500" in feed
    assert "fetch(`/api/v1/me/feed?limit=${MY_FEED_FETCH_LIMIT}`" in feed
    assert 'if (workFilter === "mine") return myItems;' in feed
    assert 'if (workFilter === "mine") return visibleItems;' in feed
    assert 'workFilter !== "mine" && hasMore && onLoadMore' in feed
    assert '@router.get("/me/feed")' in routes
    assert "Query(500, ge=1, le=1000)" in routes
