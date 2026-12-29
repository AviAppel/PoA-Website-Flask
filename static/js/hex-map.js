// hex-map.js — Interactive hex map viewer for Path of Ages
// Flat-top hexagons, axial coordinates (q, r).
// Grid defined by offset (col, row) converted to axial for storage/lookup.

'use strict';

// Terrain fill colors — edit hex values here to change map appearance.
// disconnected and urban are display-only and cannot be painted.
const TERRAIN_COLORS = {
    plains:          '#87ff87',
    forest:          '#38b839',
    dense_forest:    '#286022',
    hill:            '#f38561',
    mountain:        '#4c4a47',
    river:           '#ff85d8',
    desert:          '#fbea4e',
    tundra:          '#ffffff',
    marsh:           '#817b26',
    urban:           '#808080',     // display-only
    hazardous_land:  '#8f203b',
    shallow_water:   '#42e3df',
    deep_water:      '#2b85d5',
    hazardous_water: '#581224',
    disconnected:    '#252525',     // display-only
};

const TERRAIN_NAMES = {
    plains: 'Plains', forest: 'Forest', dense_forest: 'Dense Forest',
    hill: 'Hill', mountain: 'Mountain', river: 'River', desert: 'Desert',
    tundra: 'Tundra', marsh: 'Marsh', urban: 'Urban',
    hazardous_land: 'Hazardous Land', shallow_water: 'Shallow Water',
    deep_water: 'Deep Water', hazardous_water: 'Hazardous Water',
    disconnected: 'Disconnected',
};

const NODE_SYMBOLS = {
    resource: '◆', strategic: '✦', trade: '◈',
    magical: '✧', cultural: '◉', defensive: '⊕',
};

// Terrain options available for painting/editing (excludes display-only types)
const TERRAIN_OPTIONS = Object.keys(TERRAIN_COLORS).filter(k => k !== 'disconnected' && k !== 'urban');
const NODE_TYPES      = Object.keys(NODE_SYMBOLS);
const CITY_TYPES      = ['generic','commerce','heritage','metropolis','capital','sacred','fortified','fortress'];
const DISTRICT_TYPES  = ['farming','logging','mining','pasture','arcane','barracks','harbor','market','temple','workshop'];

// Resource definitions — seeded with fallback values, overwritten by loadConfig() from the server.
let GENERAL_RESOURCES = [
    {key:'food',name:'Food'}, {key:'wood',name:'Wood'}, {key:'stone',name:'Stone'},
    {key:'mounts',name:'Mounts'}, {key:'research',name:'Research'}, {key:'magic',name:'Magic'},
];
let UNIQUE_RESOURCES = [
    {key:'iron',name:'Iron'},
];
let LUXURY_RESOURCES = [
    {key:'narcotics',name:'Narcotics'}, {key:'spices',name:'Spices'},
    {key:'medicinal_herbs',name:'Medicinal Herbs'}, {key:'dyes',name:'Dyes'},
    {key:'magical_crystals',name:'Magical Crystals'}, {key:'gold',name:'Gold'},
    {key:'moonstone',name:'Moonstone'}, {key:'furs',name:'Furs'},
    {key:'quintessence',name:'Quintessence'},
];
let ALL_RESOURCES = [...GENERAL_RESOURCES, ...UNIQUE_RESOURCES, ...LUXURY_RESOURCES];
let LUXURY_KEYS   = new Set(LUXURY_RESOURCES.map(r => r.key));
let RESOURCE_NAME = Object.fromEntries(ALL_RESOURCES.map(r => [r.key, r.name]));

// Deterministic unique color per resource key
function _resourceColor(key) {
    let h = 0;
    for (const c of key) h = (h * 31 + c.charCodeAt(0)) & 0xFFFF;
    const hue = h % 360;
    const s = 0.70, l = 0.55;
    const cv = (1 - Math.abs(2*l - 1)) * s;
    const x  = cv * (1 - Math.abs((hue/60) % 2 - 1));
    const m  = l - cv/2;
    let r,g,b;
    if      (hue <  60) [r,g,b] = [cv, x,  0 ];
    else if (hue < 120) [r,g,b] = [x,  cv, 0 ];
    else if (hue < 180) [r,g,b] = [0,  cv, x ];
    else if (hue < 240) [r,g,b] = [0,  x,  cv];
    else if (hue < 300) [r,g,b] = [x,  0,  cv];
    else                [r,g,b] = [cv, 0,  x ];
    const to2 = v => Math.round((v+m)*255).toString(16).padStart(2,'0');
    return `#${to2(r)}${to2(g)}${to2(b)}`;
}
// Populated in HexMapViewer.loadConfig() from the server's resource_colors map.
// Falls back to _resourceColor() for any key not provided by the server.
const RESOURCE_COLORS = Object.fromEntries(ALL_RESOURCES.map(r => [r.key, _resourceColor(r.key)]));

// Alpha applied to all terrain fills so the background image shows through.
const TERRAIN_FILL_ALPHA = 0.40;

// Movement costs per terrain — seeded with fallback values, overwritten by
// loadConfig() from the server's terrains.json data: speed_cost, or
// naval_speed_cost, or the cheaper of the two when a terrain (e.g. river) has
// both. Terrain with no entry → impassable to the admin-range Dijkstra.
//
// This table (and the route-tier reduction / admin*4|8 limit formula used in
// _computeAllAdminRanges below) mirrors helpers/hex_map_helpers.py's
// route_cost_reduction()/compute_admin_range_out_of_range() — the real
// calculation engine's admin-range logic. It's a separate implementation (this
// one runs client-side for instant feedback while painting, rather than a
// server round-trip), not literally shared code, so it must be kept
// behaviorally identical by hand. The seed values below must match
// terrains.json even before loadConfig()'s fetch resolves.
// tests/test_admin_range_parity.py (Python) asserts all of this stays in sync.
const TERRAIN_MOVE_COST = {
    plains:          2,
    urban:           1,
    desert:          2,
    tundra:          2,
    forest:          3,
    hill:            3,
    marsh:           3,
    hazardous_land:  3,
    dense_forest:    4,
    mountain:        5,
    river:           1,
    shallow_water:   1,
    deep_water:      3,
    hazardous_water: 3,
};
const _TERRAIN_MOVE_IMPASSABLE = 9999;

// Portal colors — each color identifies a pair (or group) of connected portal tiles.
const PORTAL_COLORS = {
    red:    '#e04444',
    blue:   '#4466e0',
    green:  '#38b050',
    yellow: '#d4b020',
    purple: '#9040d0',
    orange: '#d06020',
    cyan:   '#18a8c8',
    white:  '#c8c8c8',
    pink:   '#e060b0',
    teal:   '#28a898',
};
const _PORTAL_COLOR_VALUES = Object.values(PORTAL_COLORS);

// Display color is derived from pair_id — purely cosmetic now (pairing
// itself is by explicit pair_id, not color; see helpers/trade_route_helpers.py
// _build_portal_map and routes/hex_map_routes.py _resolve_portal_link), so
// two unrelated pairs landing on the same color by hash coincidence is
// harmless, unlike the old scheme where that silently broke BOTH pairs.
function _portalColorForPairId(pairId) {
    if (!pairId) return '#888888';
    let hash = 0;
    for (let i = 0; i < pairId.length; i++) {
        hash = (hash * 31 + pairId.charCodeAt(i)) | 0;
    }
    const idx = Math.abs(hash) % _PORTAL_COLOR_VALUES.length;
    return _PORTAL_COLOR_VALUES[idx];
}

// Dash patterns per route tier.
const ROUTE_DASHES = [
    null,              // index 0 unused
    [4, 7],            // tier 1 — small dots
    [14, 4, 3, 4],     // tier 2 — long-short alternating
    [17, 6],           // tier 3 — long dashes
];

// Axial hex neighbor directions (flat-top).
const _AXIAL_DIRS = [[1,0],[-1,0],[0,1],[0,-1],[1,-1],[-1,1]];

// Each entry is [dq, dr, cornerA, cornerB] where cornerA/B are the two hex corner
// indices (0–5, angle = i*60° from east) forming the shared edge with that neighbor.
// Derived from flat-top geometry: corner 0 = east (0°), 1 = lower-right (60°), etc.
const _DIR_BORDER_EDGES = [
    [ 1,  0,  0, 1],   // lower-right neighbor → edge between corners 0 and 1
    [ 0,  1,  1, 2],   // bottom neighbor      → edge between corners 1 and 2
    [-1,  1,  2, 3],   // lower-left neighbor  → edge between corners 2 and 3
    [-1,  0,  3, 4],   // upper-left neighbor  → edge between corners 3 and 4
    [ 0, -1,  4, 5],   // top neighbor         → edge between corners 4 and 5
    [ 1, -1,  5, 0],   // upper-right neighbor → edge between corners 5 and 0
];

// Minimal binary min-heap used by the admin-range Dijkstra.
// Each element is [priority, ...data].
class _MinHeap {
    constructor() { this._h = []; }
    get size() { return this._h.length; }
    push(v) {
        this._h.push(v);
        let i = this._h.length - 1;
        while (i > 0) {
            const p = (i - 1) >> 1;
            if (this._h[p][0] <= this._h[i][0]) break;
            [this._h[p], this._h[i]] = [this._h[i], this._h[p]];
            i = p;
        }
    }
    pop() {
        const top = this._h[0];
        const last = this._h.pop();
        if (this._h.length > 0) {
            this._h[0] = last;
            let i = 0;
            for (;;) {
                let s = i, l = 2*i+1, r = 2*i+2;
                if (l < this._h.length && this._h[l][0] < this._h[s][0]) s = l;
                if (r < this._h.length && this._h[r][0] < this._h[s][0]) s = r;
                if (s === i) break;
                [this._h[s], this._h[i]] = [this._h[i], this._h[s]];
                i = s;
            }
        }
        return top;
    }
}

// Precomputed flat-top hex corner trig (0°, 60°, 120°, 180°, 240°, 300°).
const _HEX_COS = Array.from({ length: 6 }, (_, i) => Math.cos(Math.PI / 3 * i));
const _HEX_SIN = Array.from({ length: 6 }, (_, i) => Math.sin(Math.PI / 3 * i));

// Custom paint-mode crosshair with an explicitly declared hotspot at its exact
// center (12,12 in a 24×24 image). The system 'crosshair' keyword delegates
// rendering to the OS pointer scheme, where the drawn image can drift from the
// real event hotspot (typically under Windows' enlarged-pointer accessibility
// setting or a custom cursor scheme — the image scales/changes but the hotspot
// doesn't move with its visual center, so clicks land above/beside where the
// icon appears to be). A CSS url() cursor bypasses the OS scheme and the
// browser honors the hotspot we declare, so the visible center IS the click
// point. Black outer stroke + white inner stroke keeps it visible on any map
// color; the open gap around the center leaves the target pixel unobscured.
const _PAINT_CURSOR_SVG =
    '<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24">' +
    '<path d="M12 0v9M12 15v9M0 12h9M15 12h9" stroke="#000" stroke-width="4"/>' +
    '<path d="M12 0v9M12 15v9M0 12h9M15 12h9" stroke="#fff" stroke-width="1.5"/>' +
    '<circle cx="12" cy="12" r="1" fill="#fff" stroke="#000" stroke-width="0.75"/>' +
    '</svg>';
const _PAINT_CURSOR =
    `url("data:image/svg+xml,${encodeURIComponent(_PAINT_CURSOR_SVG)}") 12 12, crosshair`;


class HexMapViewer {
    constructor(canvasId, detailPanelId, isAdmin) {
        this.canvas      = document.getElementById(canvasId);
        this.ctx         = this.canvas.getContext('2d');
        this.detailPanel = document.getElementById(detailPanelId);
        this.isAdmin     = !!isAdmin;

        // Grid config (loaded from API, updated per-session from snapshot)
        this.cols    = 20;
        this.rows    = 15;
        this.hexSize = 40;

        // Background — plain image path
        this.bgUrl   = null;
        this.bgImage = null;
        // Background — OSD viewer for DZI support (set via attachBgViewer)
        this._bgViewer = null;
        // Background alignment tuning (world-pixel offset and scale multiplier)
        this.bgOffsetX = 0;
        this.bgOffsetY = 0;
        this.bgScale   = 1.0;

        // Layers
        this.layers = {
            terrain:          false,
            political:        true,
            regions:          false,
            nodes:            true,
            luxury_nodes:     true,
            buildings:        true,
            roads:            true,
            out_of_range:     true,
            trade_distance:   false,
            diplomatic_range: false,
        };

        // Overlay data: nation → colour string (or null = unreachable)
        this._overlayData = {};        // {nation_name: cssColor}
        this._overlayNation = null;    // currently-loaded source nation
        this._overlayLoading = false;

        // Paint modes — at most one active at a time
        this.paintMode       = null;  // terrain key, or null
        this.paintNationMode = null;  // nation name, or null
        this.paintRegionMode = null;  // region name, or null
        this.paintRouteMode  = null;  // {owner, tier} or {erase:true}, or null
        this.forbiddenTiles  = new Set();  // "q,r" keys that violate the selected nation's restrictions

        // Portal Link tool — a discrete two-click pick (not a drag-paint
        // mode like the others above), so it tracks its own "first tile
        // already picked, waiting for the second" state separately.
        this.portalLinkMode   = false;  // true while the tool is selected
        this._portalLinkFirst = null;   // {q, r} of the first tile picked, or null
        this._paintErrorTimer = null;
        this._painting    = false;
        this._midPainting = false;  // middle-mouse unown paint
        this._lastPainted = null;  // "q,r" of last painted tile (avoids duplicate API calls)

        // Undo stack — each entry is {type, tiles: Map(key → originalValue)}
        this._undoStack        = [];
        this._currentUndoBatch = null;

        // Edit mode — buffers changes for submission instead of saving directly
        this._editMode     = false;
        this._pendingEdits = new Map();  // "q,r" → { before: tile|undefined, after: tile }

        // Nation cache for owner autocomplete and buildings
        this._nationList      = null;  // [{name, color, overlord}]
        this._nationOverlords = {};   // name -> overlord name string
        this._sessionOverlords = null;  // set by loadTiles from a historical snapshot's nation_overlords, or null when viewing live
        this._nationBuildings = {};    // name -> {cities, districts}
        this._wonderList      = null;  // [{id, name, owner_nation}]
        this._marketList      = null;  // [{id, name}]
        this._portalList      = null;  // [{q, r, owner, pair_id, partner:{q,r}|null}]
        this._cityTypes       = [];    // [{key, name}] — loaded from config

        // Nation/region label caches — rebuilt when tile data changes
        this._nationLabels = null;  // Map<name, {wx, wy, wBboxW, wBboxH}>
        this._regionLabels = null;  // [{name, wx, wy, wBboxW, wBboxH, count}]

        // District def image cache: def_key -> HTMLImageElement (null if load failed)
        this._districtImages  = {};    // def_key -> HTMLImageElement | null
        // City type image cache: type_key -> HTMLImageElement (null if load failed)
        this._cityTypeImages  = {};    // city_type -> HTMLImageElement | null
        // Imperial district image cache: imperial district type key (e.g. "arsenal")
        // -> HTMLImageElement | null. Imperial districts have no def_key.
        this._imperialDistrictImages = {};
        // Default wonder image shown for all wonders on the map
        this._wonderDefaultImage = null;   // HTMLImageElement | null
        // Default capital image shown for all capitals on the map
        this._capitalDefaultImage = null;  // HTMLImageElement | null
        // In-flight icon image loads — awaited by downloadMapImage so captures
        // never render before city/wonder/district/capital icons are ready
        this._iconLoadPromises = new Set();

        // Tile data
        this.tiles        = new Map();   // "q,r" -> tile object
        this.nationColors = {};
        this.regionColors = {};          // region name -> hex color

        // Admin range
        this.nationAdmin      = new Map();  // nation name -> stored administration value
        this.nationNomadic    = new Map();  // nation name -> boolean (is nomadic)
        this._outOfRangeTiles = new Set();  // "q,r" keys of owned tiles beyond admin range
        this._adminDistData   = new Map();  // "q,r" key -> {dist, tileCost, entrance, limit, inRange, isSource}
        this._pendingAdminNations    = new Set();   // nations queued for next incremental range update
        this._adminRangeUpdateSched  = false;       // rAF already queued for range update
        this._capturingImage         = false;       // suppress paint overlays during screenshot capture

        // Visibility filtering
        this._visibilityMap = {};     // nation name -> tier (0-4); empty = not loaded yet
        this._adminView     = false;  // when true (admin toggled on), bypass all visibility filters

        // Render caches — invalidated when colors change
        this._terrainFillCache = {};  // terrain key  → rgba string
        this._rgbaCache        = {};  // "name:alpha" → rgba string

        // Cached Path2D for full-grid outline — rebuilt when grid structure changes.
        // ctx.stroke(path) is ~free JS vs 80K canvas API calls per frame at full zoom-out.
        this._outlinePath  = null;
        // Cached Path2D per terrain type — rebuilt when tile terrain data changes.
        this._terrainPaths = null;  // { terrain_key → Path2D }

        // Perf overlay — toggle with viewer.showPerfOverlay = true
        this.showPerfOverlay = false;
        this._perf = { fps: 0, frameMs: 0, cellCount: 0, drawLines: false, showIcons: false,
                       terrainBuckets: 0, nationBuckets: 0, _lastT: 0, _fpsArr: [],
                       sections: { setup: 0, cells: 0, terrain: 0, nation: 0, outlines: 0, icons: 0 } };

        // Viewport
        this.panX    = 0;
        this.panY    = 0;
        this.zoom    = 1.0;
        this.minZoom = 0.03;    // very zoomed-out overview
        this.maxZoom = 14.0;    // very detailed close-up

        // Interaction
        this.isDragging = false;
        this.hasMoved   = false;
        this.dragStart  = { x: 0, y: 0 };
        this.panStart   = { x: 0, y: 0 };
        this.selectedTile = null;
        // Live paint-mode hover target — {q, r} of the tile the cursor is
        // currently over while a paint tool is active, or null. Drawn as an
        // outline in render() so the exact tile a click will affect is always
        // visible before you click, instead of relying on the OS cursor
        // icon's own (unverifiable) hotspot alignment.
        this._hoverTile   = null;
        this._pinchDist   = null;
        this._touchMulti  = false;
        this._lastTouch   = { x: 0, y: 0 };

        this._bindEvents();
        this._initCanvas();
    }

    // -----------------------------------------------------------------------
    // Setup
    // -----------------------------------------------------------------------

    _initCanvas() {
        this._resize();
        window.addEventListener('resize', () => { this._resize(); this.render(); });
    }

    _resize() {
        const rect = this.canvas.parentElement.getBoundingClientRect();
        // viewW/viewH are CSS-pixel (logical) dimensions — everything else in
        // this class (pan/zoom math, hit-testing, screen-space label drawing)
        // is expressed in these units. The canvas's backing store is scaled
        // up by devicePixelRatio for crispness on high-DPI screens; the CSS
        // (width:100%/height:100%, set in styles.css) keeps its displayed
        // size unchanged, so this is purely a backing-store resolution bump.
        this.viewW = Math.max(rect.width,  200);
        this.viewH = Math.max(rect.height || 500, 200);
        this._dpr  = window.devicePixelRatio || 1;
        this.canvas.width  = Math.round(this.viewW * this._dpr);
        this.canvas.height = Math.round(this.viewH * this._dpr);
    }

    /**
     * Logical (CSS-pixel) viewport size + effective DPR for whichever canvas
     * is currently active. During image capture/export (_generateChangeImages,
     * downloadMapImage, downloadTerrainImage), this.canvas/this.ctx are
     * temporarily swapped to a plain offscreen canvas sized exactly to the
     * capture dimensions, with no _resize()-style DPR scaling applied — so
     * its "logical size" is just its actual width/height at dpr 1. Using
     * this helper everywhere (instead of this.viewW/viewH directly) keeps
     * pan/zoom/culling math correct in both contexts.
     */
    _viewport() {
        if (this._capturingImage) {
            return { w: this.canvas.width, h: this.canvas.height, dpr: 1 };
        }
        return { w: this.viewW, h: this.viewH, dpr: this._dpr || 1 };
    }

    /** Call when the canvas container becomes visible after being hidden. */
    show() {
        this._resize();
        this.render();
    }

    // -----------------------------------------------------------------------
    // Data loading
    // -----------------------------------------------------------------------

    async loadConfig() {
        const resp = await fetch('/api/hex-map/config');
        const cfg  = await resp.json();
        this.cols      = cfg.cols         || 20;
        this.rows      = cfg.rows         || 15;
        this.hexSize   = cfg.hex_size     || 40;
        this.bgOffsetX = cfg.bg_offset_x  ?? 0;
        this.bgOffsetY = cfg.bg_offset_y  ?? 0;
        this.bgScale   = cfg.bg_scale     || 1.0;
        if (cfg.general_resources || cfg.unique_resources || cfg.luxury_resources) {
            if (cfg.general_resources) GENERAL_RESOURCES = cfg.general_resources;
            if (cfg.unique_resources)  UNIQUE_RESOURCES  = cfg.unique_resources;
            if (cfg.luxury_resources)  LUXURY_RESOURCES  = cfg.luxury_resources;
            ALL_RESOURCES = [...GENERAL_RESOURCES, ...UNIQUE_RESOURCES, ...LUXURY_RESOURCES];
            LUXURY_KEYS   = new Set(LUXURY_RESOURCES.map(r => r.key));
            RESOURCE_NAME = Object.fromEntries(ALL_RESOURCES.map(r => [r.key, r.name]));
            for (const r of ALL_RESOURCES) {
                if (!RESOURCE_COLORS[r.key]) RESOURCE_COLORS[r.key] = _resourceColor(r.key);
            }
        }
        if (cfg.resource_colors) {
            Object.assign(RESOURCE_COLORS, cfg.resource_colors);
        }
        if (cfg.city_types) {
            this._cityTypes = cfg.city_types;
        }
        if (cfg.terrains) {
            // Rebuild movement costs from the server's terrains.json — same rule as
            // the backend: speed_cost, or naval_speed_cost, or the cheaper of the
            // two when both are set (e.g. river: crossable by road or by boat).
            for (const k of Object.keys(TERRAIN_MOVE_COST)) delete TERRAIN_MOVE_COST[k];
            for (const [k, v] of Object.entries(cfg.terrains)) {
                const cost = (v.speed_cost && v.naval_speed_cost)
                    ? Math.min(v.speed_cost, v.naval_speed_cost)
                    : (v.speed_cost || v.naval_speed_cost);
                if (cost) TERRAIN_MOVE_COST[k] = cost;
            }
        }
        if (cfg.viewer_nation) {
            this._overlayNation = cfg.viewer_nation;
        }
        this._centerView();
        this._scheduleOutlineRebuild();
        this._scheduleTerrainRebuild();
    }

    /**
     * Attach a passive OSD viewer to use as a DZI background layer.
     * Pass null to detach. When attached, the canvas background is transparent
     * and the hex map's render loop keeps the OSD viewport in sync.
     */
    attachBgViewer(v) {
        this._bgViewer = v || null;
        this.render();
    }

    /**
     * Sync the passive OSD background viewer's viewport so it lines up
     * exactly with the hex canvas's current pan/zoom state.
     */
    _syncBgViewer() {
        if (!this._bgViewer) return;
        try {
            if (!this._bgViewer.isOpen()) return;
            const ww   = this._worldWidth() * (this.bgScale || 1.0);
            const offX = this.bgOffsetX || 0;
            const offY = this.bgOffsetY || 0;
            const l    = (-this.panX / this.zoom - offX) / ww;
            const t    = (-this.panY / this.zoom - offY) / ww;
            const vp   = this._viewport();
            const w    = vp.w / this.zoom / ww;
            const h    = vp.h / this.zoom / ww;
            this._bgViewer.viewport.fitBounds(
                new OpenSeadragon.Rect(l, t, w, h), true
            );
        } catch (_) {}
    }

    /** Update grid/background config and re-render. Only provided keys are changed. */
    setGridConfig({ cols, rows, hexSize, bgOffsetX, bgOffsetY, bgScale } = {}) {
        let recenter = false;
        if (cols     != null && cols     !== this.cols)    { this.cols    = cols;     recenter = true; }
        if (rows     != null && rows     !== this.rows)    { this.rows    = rows;     recenter = true; }
        if (hexSize  != null && hexSize  !== this.hexSize) { this.hexSize = hexSize;  recenter = true; }
        if (bgOffsetX != null) this.bgOffsetX = bgOffsetX;
        if (bgOffsetY != null) this.bgOffsetY = bgOffsetY;
        if (bgScale   != null) this.bgScale   = bgScale;
        if (recenter) { this._centerView(); this._scheduleOutlineRebuild(); this._scheduleTerrainRebuild(); this._computeNationLabels(); this._computeRegionLabels(); }
        this.render();
    }

    /** Return a snapshot of current grid/background config as plain JSON. */
    getGridConfig() {
        return {
            cols:      this.cols,
            rows:      this.rows,
            hexSize:   this.hexSize,
            bgOffsetX: this.bgOffsetX,
            bgOffsetY: this.bgOffsetY,
            bgScale:   this.bgScale,
        };
    }

    /**
     * Load a plain-image background. Pass null to clear.
     * Prefer attachBgViewer() for DZI files.
     */
    async setBackground(url) {
        const newUrl = url || null;
        if (newUrl === this.bgUrl && (this.bgImage || !this.bgUrl)) return;
        this._bgViewer = null;  // detach any OSD background
        this.bgUrl   = newUrl;
        this.bgImage = null;
        if (this.bgUrl) {
            await this._loadBg(this.bgUrl);
        }
        this.render();
    }

    _loadBg(url) {
        return new Promise(resolve => {
            const img   = new Image();
            img.onload  = () => { this.bgImage = img; resolve(); };
            img.onerror = () => resolve();
            img.src     = url;
        });
    }

    /**
     * Load tiles for a session. sessionNum=null loads the live state.
     * If the response includes grid config (cols/rows/hex_size), applies them.
     */
    async loadTiles(sessionNum) {
        const url  = sessionNum != null
            ? `/api/hex-map/tiles/${sessionNum}`
            : '/api/hex-map/tiles';
        const [resp, imgResp, wonderImgResp, cityImgResp, capitalImgResp, visResp, impImgResp] = await Promise.all([
            fetch(url),
            fetch('/api/district-defs/image-map'),
            fetch('/api/wonders/default-image'),
            fetch('/api/cities/image-map'),
            fetch('/api/capitals/default-image'),
            fetch('/api/hex-map/visibility'),
            fetch('/api/imperial-districts/image-map'),
        ]);
        // /api/hex-map/tiles answers an unchanged ETag with a bare 304 and no
        // body (routes/hex_map_routes.py's hex_map_tiles) — the browser's own
        // HTTP cache usually resolves that transparently, but when it
        // doesn't, resp.json() on the empty body throws a JSON parse error
        // and aborts the rest of this function (including the image/render
        // calls below). A 304 means "nothing changed since last time", so
        // the already-loaded this.tiles/nationColors are still correct —
        // just skip re-applying them instead of trying to parse nothing.
        const unchanged      = resp.status === 304;
        const data           = unchanged ? {} : await resp.json().catch(() => ({}));
        const imgMap         = await imgResp.json().catch(() => ({}));
        const wonderImgData  = await wonderImgResp.json().catch(() => ({}));
        const cityImgMap     = await cityImgResp.json().catch(() => ({}));
        const capitalImgData = await capitalImgResp.json().catch(() => ({}));
        this._visibilityMap  = await visResp.json().catch(() => ({}));
        const impImgMap      = await impImgResp.json().catch(() => ({}));

        if (!unchanged) {
            this.tiles = new Map();
            for (const tile of (data.tiles || [])) {
                this.tiles.set(`${tile.q},${tile.r}`, tile);
            }
            this.nationColors      = data.nation_colors || {};
            this._sessionOverlords = data.nation_overlords || null;
        }
        this._rgbaCache   = {};

        // Preload district images, city type images, wonder and capital default images
        this._loadDistrictImages(imgMap);
        this._loadImperialDistrictImages(impImgMap);
        this._loadCityTypeImages(cityImgMap);
        this._loadWonderDefaultImage(wonderImgData.url || '');
        this._loadCapitalDefaultImage(capitalImgData.url || '');

        // Apply session-specific grid dimensions when present
        let recenter = false;
        if (data.cols     && data.cols     !== this.cols)    { this.cols    = data.cols;     recenter = true; }
        if (data.rows     && data.rows     !== this.rows)    { this.rows    = data.rows;     recenter = true; }
        if (data.hex_size && data.hex_size !== this.hexSize) { this.hexSize = data.hex_size; recenter = true; }
        if (recenter) this._centerView();
        this._scheduleOutlineRebuild();
        this._scheduleTerrainRebuild();
        this._nationLabels = null;
        this._regionLabels = null;
        this.nationAdmin      = new Map();
        this.nationNomadic    = new Map();
        this._outOfRangeTiles = new Set();
        this._adminDistData   = new Map();
        this._ensureNationList().then(() => {
            // _ensureNationList sets _nationOverlords from the LIVE
            // nation list, but only on its first-ever fetch — on a cached
            // call (switching between sessions after the initial load) it
            // leaves _nationOverlords untouched. Apply the session-specific
            // overlords (if this response had any — the plain, non-session
            // /api/hex-map/tiles endpoint doesn't) AFTER that, unconditionally,
            // so a historical view's vassal relationships always win
            // regardless of _ensureNationList's cache state. null means
            // "no session override" (viewing live) — keep the live data.
            if (this._sessionOverlords) this._nationOverlords = this._sessionOverlords;
            this._computeNationLabels(); this._computeRegionLabels();
            this._computeAllAdminRanges();
            this.render();
        });

        this.render();
    }

    async loadRegions() {
        try {
            const data = await (await fetch('/api/hex-map/region-list')).json();
            this.regionColors = {};
            for (const r of (data.regions || [])) this.regionColors[r.name] = r.color;
            this._rgbaCache = {};
        } catch (_) {}
    }

    // Register an in-flight icon image so captures can await it (resolves on
    // load or error; removes itself from the set when settled).
    _trackIconLoad(img) {
        const p = new Promise(resolve => {
            img.addEventListener('load',  resolve, { once: true });
            img.addEventListener('error', resolve, { once: true });
        }).then(() => this._iconLoadPromises.delete(p));
        this._iconLoadPromises.add(p);
    }

    // Wait for all currently in-flight icon images (city/wonder/district/capital).
    async _waitForIconImages(timeoutMs = 15000) {
        if (!this._iconLoadPromises.size) return;
        await Promise.race([
            Promise.all([...this._iconLoadPromises]),
            new Promise(resolve => setTimeout(resolve, timeoutMs)),
        ]);
    }

    // Make sure every icon image is actually loaded before a capture: re-fetch the
    // icon URL endpoints, retry anything missing or previously failed, then wait.
    async _ensureIconImages() {
        try {
            const [imgResp, wonderResp, cityResp, capResp, impResp] = await Promise.all([
                fetch('/api/district-defs/image-map'),
                fetch('/api/wonders/default-image'),
                fetch('/api/cities/image-map'),
                fetch('/api/capitals/default-image'),
                fetch('/api/imperial-districts/image-map'),
            ]);
            const imgMap  = await imgResp.json().catch(() => ({}));
            const wonder  = await wonderResp.json().catch(() => ({}));
            const cityMap = await cityResp.json().catch(() => ({}));
            const capital = await capResp.json().catch(() => ({}));
            const impMap  = await impResp.json().catch(() => ({}));
            // The dict loaders skip entries already cached as loaded images, so
            // this only re-requests missing or failed (null) entries.
            this._loadDistrictImages(imgMap);
            this._loadImperialDistrictImages(impMap);
            this._loadCityTypeImages(cityMap);
            if (!this._wonderDefaultImage)  this._loadWonderDefaultImage(wonder.url || '');
            if (!this._capitalDefaultImage) this._loadCapitalDefaultImage(capital.url || '');
        } catch (_) {}
        await this._waitForIconImages();
    }

    _loadDistrictImages(imgMap) {
        let pending = 0;
        for (const [key, url] of Object.entries(imgMap)) {
            if (this._districtImages[key]) continue;  // already cached
            pending++;
            const img = new Image();
            img.onload  = () => { this._districtImages[key] = img; if (--pending === 0) this.render(); };
            img.onerror = () => { this._districtImages[key] = null; if (--pending === 0) this.render(); };
            this._trackIconLoad(img);
            img.src = url;
        }
    }

    _loadImperialDistrictImages(imgMap) {
        let pending = 0;
        for (const [key, url] of Object.entries(imgMap)) {
            if (this._imperialDistrictImages[key]) continue;  // already cached
            pending++;
            const img = new Image();
            img.onload  = () => { this._imperialDistrictImages[key] = img; if (--pending === 0) this.render(); };
            img.onerror = () => { this._imperialDistrictImages[key] = null; if (--pending === 0) this.render(); };
            this._trackIconLoad(img);
            img.src = url;
        }
    }

    // The icon for a tile's district: its district def's image, or for an
    // imperial district (no def_key) the image for its type key.
    _districtImageFor(district) {
        if (district.def_key) return this._districtImages[district.def_key];
        if (district.imperial && district.type) return this._imperialDistrictImages[district.type];
        return undefined;
    }

    _loadCityTypeImages(imgMap) {
        let pending = 0;
        for (const [key, url] of Object.entries(imgMap)) {
            if (this._cityTypeImages[key]) continue;
            pending++;
            const img = new Image();
            img.onload  = () => { this._cityTypeImages[key] = img; if (--pending === 0) this.render(); };
            img.onerror = () => { this._cityTypeImages[key] = null; if (--pending === 0) this.render(); };
            this._trackIconLoad(img);
            img.src = url;
        }
    }

    _loadWonderDefaultImage(url) {
        if (!url) return;
        const img = new Image();
        img.onload  = () => { this._wonderDefaultImage = img; this.render(); };
        img.onerror = () => { this._wonderDefaultImage = null; };
        this._trackIconLoad(img);
        img.src = url;
    }

    _loadCapitalDefaultImage(url) {
        if (!url) return;
        const img = new Image();
        img.onload  = () => { this._capitalDefaultImage = img; this.render(); };
        img.onerror = () => { this._capitalDefaultImage = null; };
        this._trackIconLoad(img);
        img.src = url;
    }

    // -----------------------------------------------------------------------
    // Coordinate math
    // -----------------------------------------------------------------------

    // Offset (col, row) → axial (q, r)  [flat-top, even-q shift]
    _offsetToAxial(col, row) {
        return { q: col, r: row - Math.floor(col / 2) };
    }

    // Axial → canvas world-space pixel (center of hex)
    _axialToPixel(q, r) {
        const s = this.hexSize;
        return {
            x: s * 1.5 * q,
            y: s * Math.sqrt(3) * (r + q / 2),
        };
    }

    // Canvas world-space pixel → nearest axial coord
    _pixelToAxial(px, py) {
        const s = this.hexSize;
        const q = (2 / 3 * px) / s;
        const r = (-px / 3 + Math.sqrt(3) / 3 * py) / s;
        return this._axialRound(q, r);
    }

    _axialRound(q, r) {
        const s  = -q - r;
        let rq   = Math.round(q), rr = Math.round(r), rs = Math.round(s);
        const dq = Math.abs(rq - q), dr = Math.abs(rr - r), ds = Math.abs(rs - s);
        if      (dq > dr && dq > ds) rq = -rr - rs;
        else if (dr > ds)            rr = -rq - rs;
        return { q: rq, r: rr };
    }

    // Screen pixel → world pixel
    _screenToWorld(sx, sy) {
        return {
            x: (sx - this.panX) / this.zoom,
            y: (sy - this.panY) / this.zoom,
        };
    }

    // Grid world dimensions
    _worldWidth()  { return (this.cols * 1.5 + 0.5) * this.hexSize; }
    _worldHeight() { return (this.rows + 0.5) * this.hexSize * Math.sqrt(3); }

    _centerView() {
        const ww = this._worldWidth(), wh = this._worldHeight();
        const vp = this._viewport();
        const fitZoom = Math.min(
            vp.w / ww * 0.9,
            vp.h / wh * 0.9,
        );
        this.zoom = Math.max(this.minZoom, Math.min(this.maxZoom, fitZoom));
        this.panX = (vp.w - ww * this.zoom) / 2;
        this.panY = (vp.h - wh * this.zoom) / 2;
    }

    // -----------------------------------------------------------------------
    // Rendering
    // -----------------------------------------------------------------------

    // Add a single hex to the current path without calling beginPath — for batching.
    _hexSubpath(ctx, cx, cy, size) {
        ctx.moveTo(cx + size * _HEX_COS[0], cy + size * _HEX_SIN[0]);
        for (let i = 1; i < 6; i++) {
            ctx.lineTo(cx + size * _HEX_COS[i], cy + size * _HEX_SIN[i]);
        }
        ctx.closePath();
    }

    // Begin a new path for a single hex (selection highlight, etc.).
    _hexPath(ctx, cx, cy, size) {
        ctx.beginPath();
        this._hexSubpath(ctx, cx, cy, size);
    }

    // Build a Path2D covering every hex in the grid using an SVG path string.
    // SVG string construction + a single C++ parse is far faster than 80K canvas API calls.
    _buildOutlinePath() {
        const inner = this.hexSize - 1;
        const ox = _HEX_COS.map(c => inner * c);
        const oy = _HEX_SIN.map(s => inner * s);
        const parts = [];
        for (let col = 0; col < this.cols; col++) {
            for (let row = 0; row < this.rows; row++) {
                const { q, r } = this._offsetToAxial(col, row);
                const { x, y } = this._axialToPixel(q, r);
                parts.push(
                    `M${x+ox[0]},${y+oy[0]}` +
                    `L${x+ox[1]},${y+oy[1]}` +
                    `L${x+ox[2]},${y+oy[2]}` +
                    `L${x+ox[3]},${y+oy[3]}` +
                    `L${x+ox[4]},${y+oy[4]}` +
                    `L${x+ox[5]},${y+oy[5]}Z`
                );
            }
        }
        this._outlinePath = new Path2D(parts.join(''));
    }

    // Invalidate the cached path and schedule a rebuild during idle time.
    _scheduleOutlineRebuild() {
        this._outlinePath = null;
        const build = () => this._buildOutlinePath();
        if (window.requestIdleCallback) {
            window.requestIdleCallback(build, { timeout: 3000 });
        } else {
            setTimeout(build, 100);
        }
    }

    // Build one Path2D per terrain type covering every hex of that terrain.
    _buildTerrainPaths() {
        const inner = this.hexSize - 1;
        const ox = _HEX_COS.map(c => inner * c);
        const oy = _HEX_SIN.map(s => inner * s);
        const groups = {};
        for (let col = 0; col < this.cols; col++) {
            for (let row = 0; row < this.rows; row++) {
                const { q, r } = this._offsetToAxial(col, row);
                const { x, y } = this._axialToPixel(q, r);
                const tile    = this.tiles.get(`${q},${r}`);
                const terrain = tile ? (tile.terrain || 'disconnected') : 'disconnected';
                // Owned tiles without a terrain type let the background show through.
                if (terrain === 'disconnected' && tile?.owner) continue;
                if (!groups[terrain]) groups[terrain] = [];
                groups[terrain].push(
                    `M${x+ox[0]},${y+oy[0]}` +
                    `L${x+ox[1]},${y+oy[1]}` +
                    `L${x+ox[2]},${y+oy[2]}` +
                    `L${x+ox[3]},${y+oy[3]}` +
                    `L${x+ox[4]},${y+oy[4]}` +
                    `L${x+ox[5]},${y+oy[5]}Z`
                );
            }
        }
        this._terrainPaths = {};
        for (const [terrain, parts] of Object.entries(groups)) {
            this._terrainPaths[terrain] = new Path2D(parts.join(''));
        }
    }

    _scheduleTerrainRebuild() {
        this._terrainPaths = null;
        const build = () => this._buildTerrainPaths();
        if (window.requestIdleCallback) {
            window.requestIdleCallback(build, { timeout: 3000 });
        } else {
            setTimeout(build, 100);
        }
    }

    _drawHex(ctx, cx, cy, size, fill, stroke, lineWidth) {
        this._hexPath(ctx, cx, cy, size);
        if (fill)   { ctx.fillStyle = fill; ctx.fill(); }
        if (stroke) {
            ctx.strokeStyle = stroke;
            ctx.lineWidth   = (lineWidth || 1) / this.zoom;
            ctx.stroke();
        }
    }

    // Convert a solid hex color + alpha into an rgba string.
    _hexToRgba(hexColor, alpha) {
        const r = parseInt(hexColor.slice(1, 3), 16);
        const g = parseInt(hexColor.slice(3, 5), 16);
        const b = parseInt(hexColor.slice(5, 7), 16);
        return `rgba(${r},${g},${b},${alpha})`;
    }

    _terrainFill(terrain) {
        return this._terrainFillCache[terrain]
            || (this._terrainFillCache[terrain] =
                this._hexToRgba(TERRAIN_COLORS[terrain] || '#555555', TERRAIN_FILL_ALPHA));
    }

    _nationRgba(name, alpha) {
        const key = `${name}:${alpha}`;
        return this._rgbaCache[key]
            || (this._rgbaCache[key] =
                this._hexToRgba(this.nationColors[name] || '#888888', alpha));
    }

    _regionRgba(name, alpha) {
        const key = `region:${name}:${alpha}`;
        return this._rgbaCache[key]
            || (this._rgbaCache[key] =
                this._hexToRgba(this.regionColors[name] || '#888888', alpha));
    }

    // -----------------------------------------------------------------------
    // Viewport culling — returns iterator over [col, row] pairs in view
    // -----------------------------------------------------------------------
    *_visibleCells() {
        const s    = this.hexSize;
        const sq3  = Math.sqrt(3);
        const wl   = -this.panX / this.zoom;
        const wt   = -this.panY / this.zoom;
        const vp   = this._viewport();
        const wr   = wl + vp.w / this.zoom;
        const wb   = wt + vp.h / this.zoom;
        const margin = s * 2;

        const cMin = Math.max(0, Math.floor((wl - margin) / (s * 1.5)) - 1);
        const cMax = Math.min(this.cols - 1, Math.ceil((wr + margin) / (s * 1.5)) + 1);

        for (let col = cMin; col <= cMax; col++) {
            // For odd columns the hex centers are shifted down by 0.5 * hex_height,
            // so we subtract that to recover offset row from world-y.
            const shift = (col % 2 === 1) ? -0.5 : 0;
            const rMin = Math.max(0, Math.floor((wt - margin) / (s * sq3) + shift) - 1);
            const rMax = Math.min(this.rows - 1, Math.ceil((wb + margin) / (s * sq3) + shift) + 1);
            for (let row = rMin; row <= rMax; row++) {
                yield [col, row];
            }
        }
    }

    render() {
        const _t0 = performance.now();
        const ctx = this.ctx;
        // Map the backing store's device pixels back to CSS-pixel logical
        // coordinates for this whole frame; everything below (world
        // translate/scale, screen-space label drawing) is unaffected and
        // stays expressed in CSS pixels. During capture (_viewport() below),
        // dpr is 1 and W/H are the offscreen capture canvas's actual size.
        const { w: W, h: H, dpr } = this._viewport();
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        ctx.clearRect(0, 0, W, H);

        if (this._bgViewer) {
            this._syncBgViewer();
        } else {
            ctx.fillStyle = '#1a1a1a';
            ctx.fillRect(0, 0, W, H);
        }

        ctx.save();
        ctx.translate(this.panX, this.panY);
        ctx.scale(this.zoom, this.zoom);

        if (this.bgImage) {
            ctx.drawImage(this.bgImage, 0, 0, this._worldWidth(), this._worldHeight());
        }

        const inner      = this.hexSize - 1;
        // Skip hex outlines when they'd be < 1 screen pixel — invisible and wastes time.
        const drawLines  = inner * this.zoom >= 1.0;

        const hasTerrain   = this.layers.terrain;
        const hasPolitical = this.layers.political;
        const hasRegions   = this.layers.regions;
        const hasRoads     = this.layers.roads;

        // Flat x/y arrays per fill style — push(x, y) pairs to avoid per-hex object allocation.
        const terrainBuckets = {};  // fillStyle → Float64Array-like flat [x,y,x,y,…]
        const regionBuckets  = {};
        const nationBuckets  = {};
        const portalBuckets  = {};  // portal hex color → [x,y,…]

        // Parallel flat arrays for all visible hexes (used for outline pass and icons).
        const allX    = [];
        const allY    = [];
        const allKey  = [];
        const allTile = [];

        const _t1 = performance.now();
        for (const [col, row] of this._visibleCells()) {
            const { q, r } = this._offsetToAxial(col, row);
            const { x, y } = this._axialToPixel(q, r);
            const key       = `${q},${r}`;
            const tile      = this.tiles.get(key);

            allX.push(x);
            allY.push(y);
            allKey.push(key);
            allTile.push(tile);

            if (hasTerrain && !this._terrainPaths) {
                const terrain = tile ? (tile.terrain || 'disconnected') : 'disconnected';
                if (!(terrain === 'disconnected' && tile?.owner)) {
                    const fill = this._terrainFill(terrain);
                    if (!terrainBuckets[fill]) terrainBuckets[fill] = [];
                    terrainBuckets[fill].push(x, y);
                }
            }

            if (hasRegions && tile && tile.region) {
                const fill = this._regionRgba(tile.region, 0.45);
                if (!regionBuckets[fill]) regionBuckets[fill] = [];
                regionBuckets[fill].push(x, y);
            }

            if (hasPolitical && tile && tile.owner) {
                // If an overlay is active and has a colour for this nation,
                // use the overlay colour directly instead of the political tint.
                const overlayColor = this._overlayActive() && this._overlayData[tile.owner];
                const fill = overlayColor || this._nationRgba(tile.owner, 0.38);
                if (!nationBuckets[fill]) nationBuckets[fill] = [];
                nationBuckets[fill].push(x, y);
            }

            if (this.layers.buildings && tile && tile.portal?.pair_id) {
                const portalHex = _portalColorForPairId(tile.portal.pair_id);
                if (!portalBuckets[portalHex]) portalBuckets[portalHex] = [];
                portalBuckets[portalHex].push(x, y);
            }
        }

        // ── Terrain fills ─────────────────────────────────────────────────────
        const _t2 = performance.now();
        if (hasTerrain) {
            if (this._terrainPaths) {
                // Fast path: one ctx.fill(Path2D) per terrain type — no JS loop over hexes.
                for (const [terrain, path] of Object.entries(this._terrainPaths)) {
                    ctx.fillStyle = this._terrainFill(terrain);
                    ctx.fill(path);
                }
            } else {
                // Fallback while cache is building: viewport-culled dynamic buckets.
                for (const fill in terrainBuckets) {
                    const pts = terrainBuckets[fill];
                    ctx.beginPath();
                    for (let i = 0; i < pts.length; i += 2) this._hexSubpath(ctx, pts[i], pts[i + 1], inner);
                    ctx.fillStyle = fill;
                    ctx.fill();
                }
            }
        }

        // ── Region fills ──────────────────────────────────────────────────────
        for (const fill in regionBuckets) {
            const pts = regionBuckets[fill];
            ctx.beginPath();
            for (let i = 0; i < pts.length; i += 2) this._hexSubpath(ctx, pts[i], pts[i + 1], inner);
            ctx.fillStyle = fill;
            ctx.fill();
        }

        // ── Nation fills: one beginPath+fill per nation ───────────────────────
        const _t3 = performance.now();
        for (const fill in nationBuckets) {
            const pts = nationBuckets[fill];
            ctx.beginPath();
            for (let i = 0; i < pts.length; i += 2) this._hexSubpath(ctx, pts[i], pts[i + 1], inner);
            ctx.fillStyle = fill;
            ctx.fill();
        }

        // ── Nation borders ────────────────────────────────────────────────────
        if (hasPolitical) {
            const borderAlpha = Math.min(0.75, this.zoom * 1.5);
            ctx.save();
            ctx.strokeStyle = `rgba(0,0,0,${borderAlpha.toFixed(3)})`;
            ctx.lineWidth   = 1 / this.zoom;
            ctx.lineCap     = 'butt';
            ctx.beginPath();
            for (let i = 0; i < allX.length; i++) {
                const tile = allTile[i];
                if (!tile?.owner) continue;
                const tq = tile.q, tr = tile.r;
                const cx = allX[i],  cy = allY[i];
                for (const [dq, dr, ca, cb] of _DIR_BORDER_EDGES) {
                    const nb = this.tiles.get(`${tq + dq},${tr + dr}`);
                    if (nb?.owner === tile.owner) continue;
                    ctx.moveTo(cx + inner * _HEX_COS[ca], cy + inner * _HEX_SIN[ca]);
                    ctx.lineTo(cx + inner * _HEX_COS[cb], cy + inner * _HEX_SIN[cb]);
                }
            }
            ctx.stroke();
            ctx.restore();
        }

        // ── Grid outlines ─────────────────────────────────────────────────────
        // When many hexes are visible, use the pre-built Path2D: ctx.stroke(path) costs
        // no JS loop regardless of hex count. When few hexes are visible, viewport-culled
        // live path is cheaper (avoids GPU processing thousands of off-screen hexes).
        const _t4 = performance.now();
        if (drawLines) {
            // Fade lines out as zoom decreases — full opacity above zoom 0.4, approaches 0 near minZoom.
            const lineFade  = Math.min(1, this.zoom / 0.4);
            const baseAlpha = 0.2;
            ctx.strokeStyle = `rgba(0,0,0,${(baseAlpha * lineFade).toFixed(3)})`;
            ctx.lineWidth   = 1 / this.zoom;
            if (allX.length > 500 && this._outlinePath) {
                ctx.stroke(this._outlinePath);
            } else {
                ctx.beginPath();
                for (let i = 0; i < allX.length; i++) this._hexSubpath(ctx, allX[i], allY[i], inner);
                ctx.stroke();
            }
        }

        // ── Routes (dashed lines connecting route tiles and adjacent cities) ────
        // Line width scales with zoom: 3.5 screen-px at zoom ≥ 0.875, thinner when zoomed out.
        if (hasRoads) {
            const routeLW    = Math.max(0.8, Math.min(4, 3.5 / this.zoom));
            const drawnEdges = new Set();
            ctx.save();
            ctx.lineCap  = 'round';
            ctx.lineWidth = routeLW;
            for (let i = 0; i < allTile.length; i++) {
                const tile = allTile[i];
                if (!tile?.route?.owner) continue;
                const q     = tile.q, r = tile.r;
                const sx    = allX[i], sy = allY[i];
                const tier  = Math.min(3, Math.max(1, tile.route.tier || 1));
                const color = this._nationRgba(tile.route.owner, 1.0);
                const dash  = ROUTE_DASHES[tier];
                for (const [dq, dr] of _AXIAL_DIRS) {
                    const nq   = q + dq, nr = r + dr;
                    const nkey = `${nq},${nr}`;
                    const ekey = allKey[i] < nkey ? `${allKey[i]}|${nkey}` : `${nkey}|${allKey[i]}`;
                    if (drawnEdges.has(ekey)) continue;
                    const nb = this.tiles.get(nkey);
                    if (!nb?.route?.owner && !nb?.city && !nb?.capital) continue;
                    drawnEdges.add(ekey);
                    const { x: nx, y: ny } = this._axialToPixel(nq, nr);

                    const nbTier  = nb?.route?.tier ? Math.min(3, Math.max(1, nb.route.tier)) : 0;
                    const nbOwner = nb?.route?.owner || null;
                    const split   = nbTier && (nbTier !== tier || nbOwner !== tile.route.owner);
                    if (split) {
                        // Different tier or owner — draw each half in its own style
                        const mx = (sx + nx) / 2, my = (sy + ny) / 2;
                        ctx.setLineDash(dash);
                        ctx.strokeStyle = color;
                        ctx.beginPath(); ctx.moveTo(sx, sy); ctx.lineTo(mx, my); ctx.stroke();
                        ctx.setLineDash(ROUTE_DASHES[nbTier]);
                        ctx.strokeStyle = this._nationRgba(nbOwner, 1.0);
                        ctx.beginPath(); ctx.moveTo(mx, my); ctx.lineTo(nx, ny); ctx.stroke();
                    } else {
                        // Same tier + owner, or endpoint is city/capital — full line in this tile's style
                        ctx.setLineDash(dash);
                        ctx.strokeStyle = color;
                        ctx.beginPath(); ctx.moveTo(sx, sy); ctx.lineTo(nx, ny); ctx.stroke();
                    }
                }
            }
            ctx.setLineDash([]);
            ctx.restore();
        }

        // ── Forbidden tiles overlay (territory restriction, paint mode only) ──
        if (this.forbiddenTiles.size && this.paintNationMode && !this._capturingImage) {
            ctx.beginPath();
            for (const [col, row] of this._visibleCells()) {
                const { q, r } = this._offsetToAxial(col, row);
                if (this.forbiddenTiles.has(`${q},${r}`)) {
                    const { x, y } = this._axialToPixel(q, r);
                    this._hexSubpath(ctx, x, y, inner);
                }
            }
            ctx.fillStyle = 'rgba(200,0,0,0.35)';
            ctx.fill();
        }

        // ── Selection highlight (single hex, drawn on top) ────────────────────
        if (this.selectedTile && !this._capturingImage) {
            const { x, y } = this._axialToPixel(this.selectedTile.q, this.selectedTile.r);
            this._drawHex(ctx, x, y, inner, 'rgba(255,255,100,0.25)', '#ffff44', 2.5);
        }

        // ── Paint hover highlight — the exact tile a click will affect right
        //    now, drawn as a bright outline with no fill so the tile's own
        //    color stays visible underneath. This is the authoritative
        //    answer to "what will painting here do", independent of exactly
        //    where the OS renders the cursor icon itself. ──────────────────
        if (this._hoverTile && !this._capturingImage) {
            const { x, y } = this._axialToPixel(this._hoverTile.q, this._hoverTile.r);
            this._drawHex(ctx, x, y, inner, null, '#ffffff', 3);
        }

        // ── Portal Link tool's first pick — stays highlighted (distinct
        //    color from the plain hover outline above) while waiting for
        //    the second click, including after panning the map away from it. ──
        if (this._portalLinkFirst && !this._capturingImage) {
            const { x, y } = this._axialToPixel(this._portalLinkFirst.q, this._portalLinkFirst.r);
            this._drawHex(ctx, x, y, inner, 'rgba(255,68,255,0.2)', '#ff44ff', 3.5);
        }

        // ── Nodes (rendered at all zoom levels — just get smaller) ──────────
        const _t5 = performance.now();
        const doNodes       = this.layers.nodes;
        const doLuxuryNodes = this.layers.luxury_nodes;
        if (doNodes || doLuxuryNodes) {
            for (let i = 0; i < allX.length; i++) {
                const tile = allTile[i];
                if (tile) this._drawNode(ctx, allX[i], allY[i], tile, doNodes, doLuxuryNodes);
            }
        }

        // ── Buildings / capitals (rendered at all zoom levels — just get smaller) ──
        if (this.layers.buildings) {
            for (let i = 0; i < allX.length; i++) {
                const tile = allTile[i];
                if (tile) this._drawBuildings(ctx, allX[i], allY[i], tile);
            }
        }

        // ── Portal ovals (drawn after buildings so they render above cities) ──
        if (this.layers.buildings) {
            const lw  = Math.max(2, 3.5 / this.zoom);
            const rx  = inner * 0.60;   // 25% larger than the previous 0.48
            const ry  = inner * 0.30;   // 25% larger than the previous 0.24
            const rot = Math.PI / 8 + Math.PI / 2;   // ~112.5° (22.5° + 90°)
            for (const color in portalBuckets) {
                const pts = portalBuckets[color];
                ctx.strokeStyle = color;
                ctx.lineWidth   = lw;
                for (let i = 0; i < pts.length; i += 2) {
                    ctx.beginPath();
                    ctx.ellipse(pts[i], pts[i+1], rx, ry, rot, 0, Math.PI * 2);
                    ctx.stroke();
                }
            }
        }

        // ── Out-of-range icons (warning triangle on each tile beyond admin range) ──
        if (this.layers['out_of_range'] && this._outOfRangeTiles.size) {
            const oorPos = [];
            for (let i = 0; i < allX.length; i++) {
                if (!this._outOfRangeTiles.has(allKey[i])) continue;
                const owner = this.tiles.get(allKey[i])?.owner;
                if (!this._canSeePrivate(owner)) continue;
                oorPos.push([allX[i], allY[i]]);
            }
            if (oorPos.length) {
                const s = Math.max(7, Math.min(this.hexSize * 0.36, 18));
                const h = s * 1.05;
                ctx.save();
                // Batch fill all triangles
                ctx.beginPath();
                for (const [cx, cy] of oorPos) {
                    ctx.moveTo(cx,           cy - h * 0.65);
                    ctx.lineTo(cx + s * 0.6, cy + h * 0.38);
                    ctx.lineTo(cx - s * 0.6, cy + h * 0.38);
                    ctx.closePath();
                }
                ctx.fillStyle = 'rgba(255, 175, 0, 0.88)';
                ctx.fill();
                ctx.strokeStyle = 'rgba(120, 60, 0, 0.9)';
                ctx.lineWidth   = Math.max(0.8, s * 0.08);
                ctx.stroke();
                // "!" text pass
                ctx.fillStyle    = 'rgba(70, 25, 0, 1)';
                ctx.font         = `bold ${Math.max(4, Math.round(s * 0.55))}px sans-serif`;
                ctx.textAlign    = 'center';
                ctx.textBaseline = 'middle';
                for (const [cx, cy] of oorPos) {
                    ctx.fillText('!', cx, cy + h * 0.07);
                }
                ctx.restore();
            }
        }

        ctx.restore();

        // ── Nation name labels (screen space, drawn over everything) ──────────
        this._drawNationLabels();
        this._drawRegionLabels();

        // ── Perf bookkeeping (cheap — always runs) ────────────────────────────
        const _t6 = performance.now();
        const p = this._perf;
        p.frameMs       = _t6 - _t0;
        p.cellCount     = allX.length;
        p.drawLines     = drawLines;
        p.showIcons     = this.layers.buildings;
        p.terrainBuckets = Object.keys(terrainBuckets).length;
        p.nationBuckets  = Object.keys(nationBuckets).length;
        p.sections = { setup: _t1 - _t0, cells: _t2 - _t1, terrain: _t3 - _t2,
                       nation: _t4 - _t3, outlines: _t5 - _t4, icons: _t6 - _t5 };
        if (p._lastT) {
            p._fpsArr.push(1000 / (_t0 - p._lastT));
            if (p._fpsArr.length > 20) p._fpsArr.shift();
            p.fps = p._fpsArr.reduce((a, b) => a + b, 0) / p._fpsArr.length;
        }
        p._lastT = _t0;

        if (this.showPerfOverlay) this._drawPerfOverlay();
    }

    _drawPerfOverlay() {
        const p   = this._perf;
        const ctx = this.ctx;
        const s   = p.sections;
        const fmt = v => v.toFixed(1).padStart(5);
        const lines = [
            `FPS ${p.fps.toFixed(1).padStart(5)}   frame ${p.frameMs.toFixed(1)}ms`,
            `cells    ${fmt(s.cells)}ms  (${p.cellCount} hexes)`,
            `terrain  ${fmt(s.terrain)}ms  (${p.terrainBuckets} buckets)`,
            `nation   ${fmt(s.nation)}ms  (${p.nationBuckets} buckets)`,
            `outlines ${fmt(s.outlines)}ms  (${p.drawLines ? 'drawn' : 'skipped'})`,
            `icons    ${fmt(s.icons)}ms  (${p.showIcons ? 'drawn' : 'skipped'})`,
            `setup    ${fmt(s.setup)}ms`,
        ];
        ctx.save();
        ctx.font = 'bold 12px monospace';
        ctx.textBaseline = 'top';
        const lh  = 16, pad = 8;
        const maxW = Math.max(...lines.map(l => ctx.measureText(l).width));
        ctx.fillStyle = 'rgba(0,0,0,0.72)';
        ctx.fillRect(pad - 4, pad - 4, maxW + 16, lines.length * lh + 10);
        ctx.fillStyle = '#00ff88';
        lines.forEach((l, i) => ctx.fillText(l, pad, pad + i * lh));
        ctx.restore();
    }

    _drawNationLabels() {
        if (!this._nationLabels || !this.layers.political) return;
        const ctx = this.ctx;
        ctx.save();
        ctx.textAlign    = 'center';
        ctx.textBaseline = 'middle';
        const vp = this._viewport();

        for (const lb of this._nationLabels) {
            const { name } = lb;
            // Convert world centroid → screen
            const sx = lb.wx * this.zoom + this.panX;
            const sy = lb.wy * this.zoom + this.panY;

            // Skip if centroid is off-screen (with generous margin)
            if (sx < -200 || sx > vp.w + 200 ||
                sy < -200 || sy > vp.h + 200) continue;

            // Compute font size: fill ~60% of bbox width, clamped
            const bboxWScreen = lb.wBboxW * this.zoom;
            let fontSize = Math.min(bboxWScreen * 0.18, 52);
            fontSize = Math.max(fontSize, 5);

            // Shrink until name fits within bbox width
            ctx.font = `bold italic ${fontSize}px serif`;
            while (fontSize > 5 && ctx.measureText(name).width > bboxWScreen * 0.85) {
                fontSize -= 1;
                ctx.font = `bold italic ${fontSize}px serif`;
            }

            // Skip labels that would be tiny and unreadable
            if (fontSize < 6) continue;

            const overlord = this._nationOverlords[name] || '';
            const ovFontSize = Math.max(6, fontSize * 0.55);

            // Draw name shadow + text
            ctx.shadowColor = 'rgba(0,0,0,0.75)';
            ctx.shadowBlur  = Math.max(2, fontSize * 0.25);
            ctx.fillStyle   = '#ffffff';
            ctx.font = `bold italic ${fontSize}px serif`;
            ctx.fillText(name, sx, sy);

            // Draw overlord below, if present
            if (overlord && ovFontSize >= 6) {
                ctx.font = `italic ${ovFontSize}px serif`;
                ctx.shadowBlur = Math.max(2, ovFontSize * 0.25);
                ctx.fillText(`(${overlord})`, sx, sy + fontSize * 0.72);
            }
        }

        ctx.shadowBlur = 0;
        ctx.restore();
    }

    /** One-shot render + console.table breakdown — call from browser console. */
    profileRender() {
        this.render();
        const p = this._perf;
        console.log(`%cHexMap profile — ${p.cellCount} cells, ${p.frameMs.toFixed(1)}ms total`, 'font-weight:bold');
        console.table(Object.fromEntries(
            Object.entries(p.sections).map(([k, v]) => [k, { ms: +v.toFixed(2), pct: +(v / p.frameMs * 100).toFixed(1) }])
        ));
    }

    // Returns true if the viewer can see visibility-gated info (districts, admin range)
    // for the given nation owner.  Admins with _adminView bypass this.
    // _capturePublicView forces the no-nation-player perspective (nothing private visible).
    _canSeePrivate(owner) {
        if (this._capturePublicView) return false;
        if (this._adminView || !owner) return true;
        return (this._visibilityMap[owner] ?? 0) >= 3;
    }

    _drawBuildings(ctx, cx, cy, tile) {
        const s       = this.hexSize;
        // Scale with hex size but guarantee a minimum screen footprint at any zoom level.
        const szCity  = Math.max(10 / this.zoom, s * 1.5);  // city
        const szWond  = Math.max(10 / this.zoom, s * 1.5);  // wonder
        const szDist  = Math.max(10 / this.zoom, s * 1.5);  // district
        ctx.shadowColor = 'rgba(0,0,0,0.85)';
        ctx.shadowBlur  = 3 / this.zoom;

        const _drawImg = (img, fallbackChar, sz) => {
            if (img) {
                ctx.drawImage(img, cx - sz / 2, cy - sz / 2, sz, sz);
            } else {
                const fSz = Math.max(7 / this.zoom, s * 0.32);
                ctx.font         = `${fSz}px sans-serif`;
                ctx.textAlign    = 'center';
                ctx.textBaseline = 'middle';
                ctx.fillStyle    = '#ffffff';
                ctx.fillText(fallbackChar, cx, cy);
            }
        };

        // Draw order: capital (bottom) → wonder → bandit camp → city (top) → district
        const showDistrict = tile.district && this._canSeePrivate(tile.owner);
        if (tile.capital) this._drawCapital(ctx, cx, cy, tile);
        if (tile.wonder)   _drawImg(this._wonderDefaultImage, '✦', szWond);
        if (tile.bandit_camp) {
            const bcSz = Math.max(10 / this.zoom, s * 1.5);
            ctx.fillStyle = '#000000';
            ctx.beginPath();
            ctx.arc(cx, cy, bcSz / 2, 0, Math.PI * 2);
            ctx.fill();
            ctx.strokeStyle = '#ff4444';
            ctx.lineWidth = Math.max(2 / this.zoom, 0.6);
            ctx.stroke();
            const fSz = Math.max(7 / this.zoom, s * 0.4);
            ctx.font = `bold ${fSz}px sans-serif`;
            ctx.textAlign = 'center';
            ctx.textBaseline = 'middle';
            ctx.fillStyle = '#ff4444';
            ctx.fillText('⚔', cx, cy);
        }
        if (tile.city || showDistrict) ctx.globalAlpha = 0.6;
        if (tile.city)        _drawImg(tile.city.type ? this._cityTypeImages[tile.city.type] : undefined, '🏛', szCity);
        if (showDistrict)     _drawImg(this._districtImageFor(tile.district), '⬡', szDist);
        ctx.globalAlpha = 1;

        ctx.shadowBlur = 0;
    }

    _drawNode(ctx, cx, cy, tile, doRegular = true, doLuxury = true) {
        if (!tile.node) return;
        const s       = this.hexSize;
        const rKey    = tile.node.resource_type || tile.node.value || tile.node.type;
        const isLuxury = LUXURY_KEYS.has(rKey);
        if (isLuxury ? !doLuxury : !doRegular) return;

        const col = RESOURCE_COLORS[rKey] || '#aaaaaa';
        // Scale with hex size but guarantee a minimum screen footprint at any zoom level.
        const sz  = Math.max(3 / this.zoom, s * 0.75);
        ctx.fillStyle   = col;
        ctx.strokeStyle = 'rgba(0,0,0,0.7)';
        ctx.lineWidth   = 1 / this.zoom;

        if (isLuxury) {
            ctx.fillRect(cx - sz/2, cy - sz/2, sz, sz);
            ctx.strokeRect(cx - sz/2, cy - sz/2, sz, sz);
        } else {
            ctx.beginPath();
            ctx.arc(cx, cy, sz/2, 0, Math.PI * 2);
            ctx.fill();
            ctx.stroke();
        }
    }

    _drawCapital(ctx, cx, cy, tile) {
        if (!tile.capital) return;
        const s  = this.hexSize;
        const sz = Math.max(10 / this.zoom, s * 1.5);
        ctx.shadowColor = 'rgba(0,0,0,0.85)';
        ctx.shadowBlur  = 4 / this.zoom;
        if (this._capitalDefaultImage) {
            ctx.drawImage(this._capitalDefaultImage, cx - sz / 2, cy - sz / 2, sz, sz);
        } else {
            ctx.font         = `${sz}px sans-serif`;
            ctx.textAlign    = 'center';
            ctx.textBaseline = 'middle';
            ctx.fillStyle    = '#ffd700';
            ctx.fillText('★', cx, cy);
        }
        ctx.shadowBlur = 0;
    }

    // -----------------------------------------------------------------------
    // Event handling
    // -----------------------------------------------------------------------

    _bindEvents() {
        const c = this.canvas;
        c.addEventListener('contextmenu', e => e.preventDefault());
        c.addEventListener('mousedown', e => {
            if (this._capturingImage) return;
            if (e.button === 2) { this._startPan(e.clientX, e.clientY); return; }
            if (e.button === 1) {
                e.preventDefault();
                if (!this._editMode) return;
                this._midPainting = true;
                this._lastPainted = null;
                this._currentUndoBatch = { type: 'unown', tiles: new Map() };
                this._paintUnownedAt(e.clientX, e.clientY);
                return;
            }
            this._onDown(e.clientX, e.clientY);
        });
        c.addEventListener('mousemove', e => {
            if (this._midPainting) { this._paintUnownedAt(e.clientX, e.clientY); return; }
            this._onMove(e.clientX, e.clientY);
        });
        c.addEventListener('mouseup', e => {
            if (e.button === 1) {
                this._midPainting = false;
                this._lastPainted = null;
                this._finalizeUndoBatch();
                return;
            }
            this._onUp(e.clientX, e.clientY);
        });
        c.addEventListener('mouseleave', () => {
            this.isDragging   = false;
            this._painting    = false;
            this._midPainting = false;
            this._finalizeUndoBatch();
            this._updateCursor();
            if (this._hoverTile) { this._hoverTile = null; this.render(); }
        });
        document.addEventListener('keydown', e => {
            if (e.key === 'Escape') {
                this.setPaintMode(null);
                this.setPaintNationMode(null);
                this.setPaintRegionMode(null);
                this.setPaintNodeMode(null);
                this.setPortalLinkMode(false);
                this.canvas.dispatchEvent(new CustomEvent('hexmap:pantool', { bubbles: true }));
            }
            if ((e.ctrlKey || e.metaKey) && e.key === 'z' && !e.shiftKey) {
                e.preventDefault();
                this.undo();
            }
        });
        c.addEventListener('wheel',      e => this._onWheel(e), { passive: false });
        c.addEventListener('touchstart',  e => this._onTouchStart(e),  { passive: false });
        c.addEventListener('touchmove',   e => this._onTouchMove(e),   { passive: false });
        c.addEventListener('touchend',    e => this._onTouchEnd(e));
        c.addEventListener('touchcancel', () => this._onTouchCancel());
        c.style.cursor = 'grab';
    }

    // -----------------------------------------------------------------------
    // Layer and paint-mode controls (called from map.html toolbar)
    // -----------------------------------------------------------------------

    setLayer(name, enabled) {
        if (name in this.layers) {
            this.layers[name] = enabled;
            if ((name === 'trade_distance' || name === 'diplomatic_range') && enabled) {
                // Load overlay for current overlay nation (user's nation or selected tile owner)
                if (this._overlayNation) {
                    this._loadOverlay(this._overlayNation);
                } else {
                    this._loadDefaultOverlayNation();
                }
            }
            this.render();
        }
    }

    // ── Overlay helpers ──────────────────────────────────────────────────────
    _overlayActive() {
        return this.layers.trade_distance || this.layers.diplomatic_range;
    }

    async _loadDefaultOverlayNation() {
        // Try to find the user's ruling nation via the nation list
        if (!this._nationList) await this._ensureNationList();
        // Use the first nation we can, or skip
        if (this._nationList && this._nationList.length > 0) {
            // Prefer a nation the user might own — we don't know here so just
            // wait until a tile is clicked. Show nothing until then.
        }
    }

    async _loadOverlay(nationName) {
        if (!nationName || this._overlayLoading) return;
        this._overlayLoading = true;
        const mode = this.layers.diplomatic_range ? 'diplomatic_range' : 'trade_distance';
        try {
            const label = document.getElementById('overlay-nation-label');
            if (label) { label.textContent = '(loading…)'; label.style.display = ''; }

            let data = {};
            if (mode === 'diplomatic_range') {
                const r = await fetch(`/api/hex-map/diplomatic-range?nation=${encodeURIComponent(nationName)}`);
                if (r.ok) {
                    const j = await r.json();
                    const dipRange = j.dip_range || 0;
                    for (const [name, info] of Object.entries(j.nations || {})) {
                        data[name] = info.in_range ? '#3cb86e' : '#c03838';
                    }
                }
            } else {
                const r = await fetch(`/api/hex-map/trade-distances?nation=${encodeURIComponent(nationName)}`);
                if (r.ok) {
                    const j = await r.json();
                    const DELAY_COLORS = [
                        '#2dc050',  // 0 — instant / same market
                        '#90c830',  // 1
                        '#d4a820',  // 2
                        '#d46418',  // 3
                        '#b82828',  // 4+
                    ];
                    for (const [name, info] of Object.entries(j.distances || {})) {
                        data[name] = info.connectable
                            ? DELAY_COLORS[Math.min(info.delay ?? 4, 4)]
                            : '#505050';
                    }
                }
            }
            data[nationName] = '#3a78d0';  // source nation = blue
            this._overlayData   = data;
            this._overlayNation = nationName;
            if (label) { label.textContent = nationName; label.style.display = ''; }
        } catch (e) {
            console.warn('Overlay load failed:', e);
        } finally {
            this._overlayLoading = false;
            this.render();
        }
    }

    setPaintMode(terrainKey) {
        this.paintMode       = terrainKey || null;
        this.paintNationMode = null;
        this.paintRegionMode = null;
        this.paintRouteMode  = null;
        this.paintNodeMode   = null;
        this.portalLinkMode   = false;
        this._portalLinkFirst = null;
        this.forbiddenTiles  = new Set();
        this._hoverTile      = null;
        this._updateCursor();
        this.render();
    }

    setPaintRegionMode(regionName) {
        this.paintRegionMode = regionName || null;
        this.paintMode       = null;
        this.paintNationMode = null;
        this.paintRouteMode  = null;
        this.paintNodeMode   = null;
        this.portalLinkMode   = false;
        this._portalLinkFirst = null;
        this.forbiddenTiles  = new Set();
        this._hoverTile      = null;
        this._updateCursor();
        this.render();
    }

    setPaintRouteMode(owner, tier) {
        if (tier === 'erase') {
            this.paintRouteMode = { erase: true };
        } else if (owner && tier) {
            this.paintRouteMode = { owner, tier: parseInt(tier) };
        } else {
            this.paintRouteMode = null;
        }
        this.paintMode       = null;
        this.paintNationMode = null;
        this.paintRegionMode = null;
        this.paintNodeMode   = null;
        this.portalLinkMode   = false;
        this._portalLinkFirst = null;
        this.forbiddenTiles  = new Set();
        this._hoverTile      = null;
        this._updateCursor();
        this.render();
    }

    async setPaintNationMode(nationName) {
        this.paintNationMode = nationName || null;
        this.paintMode       = null;
        this.paintRegionMode = null;
        this.paintRouteMode  = null;
        this.paintNodeMode   = null;
        this.portalLinkMode   = false;
        this._portalLinkFirst = null;
        this.forbiddenTiles  = new Set();
        this._hoverTile      = null;
        this._updateCursor();
        if (nationName && nationName !== '__unowned__') {
            try {
                const resp = await fetch(`/api/hex-map/nation/${encodeURIComponent(nationName)}/restriction-tiles`);
                if (resp.ok) {
                    const data = await resp.json();
                    this.forbiddenTiles = new Set((data.forbidden || []).map(([q, r]) => `${q},${r}`));
                }
            } catch (_) {}
        }
        this.render();
    }

    setPaintNodeMode(resourceKey) {
        // resourceKey: a resource key string to paint, '__erase__' to remove nodes, or null to exit mode.
        this.paintNodeMode   = resourceKey || null;
        this.paintMode       = null;
        this.paintNationMode = null;
        this.paintRegionMode = null;
        this.paintRouteMode  = null;
        this.portalLinkMode   = false;
        this._portalLinkFirst = null;
        this.forbiddenTiles  = new Set();
        this._hoverTile      = null;
        this._updateCursor();
        this.render();
    }

    /** Portal Link tool — click one tile, then another, to pair them. Unlike
     * the drag-paint modes above, this is a discrete two-click pick, so it
     * doesn't go through _onDown/_paintAt at all; see _onClickWorld. */
    setPortalLinkMode(enabled) {
        this.portalLinkMode   = !!enabled;
        this._portalLinkFirst = null;
        this.paintMode        = null;
        this.paintNationMode  = null;
        this.paintRegionMode  = null;
        this.paintRouteMode   = null;
        this.paintNodeMode    = null;
        this.forbiddenTiles   = new Set();
        this._hoverTile       = null;
        this._updateCursor();
        if (this.portalLinkMode) this._ensurePortalList();  // prefetch so the first click's pick is instant
        this.render();
    }

    _showPaintError(msg, durationMs = 4000) {
        const el = document.getElementById('hex-paint-error');
        if (!el) return;
        el.textContent = msg;
        el.style.display = 'block';
        clearTimeout(this._paintErrorTimer);
        this._paintErrorTimer = setTimeout(() => { el.style.display = 'none'; }, durationMs);
    }

    _updateCursor() {
        this.canvas.style.cursor = (this.paintMode || this.paintNationMode || this.paintRegionMode || this.paintRouteMode || this.paintNodeMode || this.portalLinkMode) ? _PAINT_CURSOR : 'grab';
    }

    _startPan(cx, cy) {
        if (this._capturingImage) return;
        this.isDragging = true;
        this.hasMoved   = false;
        this.dragStart  = { x: cx, y: cy };
        this.panStart   = { x: this.panX, y: this.panY };
        this.canvas.style.cursor = 'grabbing';
    }

    _onDown(cx, cy) {
        if (this._capturingImage) return;
        if (this.paintMode || this.paintNationMode || this.paintRegionMode || this.paintRouteMode || this.paintNodeMode) {
            this._painting    = true;
            this._lastPainted = null;
            // Dead zone so a single click near a tile boundary can't paint a
            // second (neighboring) tile from the tiny, involuntary mouse
            // movement that happens while physically pressing a button — the
            // same 3px threshold _onMove/_onUp already use to tell a click
            // from a drag (see hasMoved below). Painting the SAME tile again
            // as the pointer wobbles is harmless (dedup'd by _lastPainted);
            // this only stops it from reaching a DIFFERENT tile before the
            // move is clearly deliberate.
            this._paintStartX = cx;
            this._paintStartY = cy;
            this._paintMoved   = false;
            this._paintBlockedCount = 0;
            const type = this.paintNationMode ? 'nation' : this.paintRegionMode ? 'region' : this.paintRouteMode ? 'route' : this.paintNodeMode ? 'node' : 'terrain';
            this._currentUndoBatch = { type, tiles: new Map() };
            this._paintAt(cx, cy);
        } else {
            this._startPan(cx, cy);
        }
    }

    _onMove(cx, cy) {
        if (this._painting && (this.paintMode || this.paintNationMode || this.paintRegionMode || this.paintRouteMode || this.paintNodeMode)) {
            if (!this._paintMoved) {
                const dx = cx - this._paintStartX, dy = cy - this._paintStartY;
                if (Math.abs(dx) > 3 || Math.abs(dy) > 3) {
                    this._paintMoved = true;
                } else {
                    return;  // still within the click's dead zone — don't retarget yet
                }
            }
            this._paintAt(cx, cy);
            return;
        }
        if (!this.isDragging) {
            this._updateHoverTile(cx, cy);
            return;
        }
        const dx = cx - this.dragStart.x, dy = cy - this.dragStart.y;
        if (Math.abs(dx) > 3 || Math.abs(dy) > 3) this.hasMoved = true;
        this.panX = this.panStart.x + dx;
        this.panY = this.panStart.y + dy;
        this.render();
    }

    /** Track which tile the cursor is over while a paint tool is active (but
     * not currently painting), so render() can outline it — the exact tile a
     * click will affect, visible before you click. Cleared when no paint
     * tool is selected. */
    _updateHoverTile(cx, cy) {
        const inPaintMode = this.paintMode || this.paintNationMode || this.paintRegionMode || this.paintRouteMode || this.paintNodeMode || this.portalLinkMode;
        if (!inPaintMode) {
            if (this._hoverTile) { this._hoverTile = null; this.render(); }
            return;
        }
        const rect  = this.canvas.getBoundingClientRect();
        const world = this._screenToWorld(cx - rect.left, cy - rect.top);
        const axial = this._pixelToAxial(world.x, world.y);
        if (!this._hoverTile || this._hoverTile.q !== axial.q || this._hoverTile.r !== axial.r) {
            this._hoverTile = axial;
            this.render();
        }
    }

    _onUp(cx, cy) {
        if (this._painting) {
            this._painting    = false;
            this._lastPainted = null;
            this._finalizeUndoBatch();
            return;
        }
        this.isDragging = false;
        this._updateCursor();
        if (!this.hasMoved) this._onClickWorld(cx, cy);
    }

    _finalizeUndoBatch() {
        if (this._currentUndoBatch && this._currentUndoBatch.tiles.size > 0) {
            this._undoStack.push(this._currentUndoBatch);
            if (this._undoStack.length > 50) this._undoStack.shift();
        }
        // A drag across mixed terrain can silently skip several route tiles
        // in a row (see _paintAt's blocked-terrain check) — one tile's worth
        // of fading error text is easy to miss mid-drag, so summarize the
        // whole gesture here once it ends.
        if (this._paintBlockedCount > 1) {
            this._showPaintError(`${this._paintBlockedCount} tile(s) skipped — blocked terrain.`, 7000);
        }
        this._paintBlockedCount = 0;
        this._currentUndoBatch = null;
    }

    undo() {
        if (!this._undoStack.length) return;
        const batch = this._undoStack.pop();
        for (const [key, originalValue] of batch.tiles) {
            const [q, r] = key.split(',').map(Number);
            const existing = this.tiles.get(key) || { q, r };
            let field, apiPayload;
            if (batch.type === 'terrain') {
                field      = { terrain: originalValue };
                apiPayload = { terrain: originalValue };
            } else if (batch.type === 'nation') {
                field      = { owner: originalValue };
                apiPayload = { owner: originalValue };
            } else if (batch.type === 'unown') {
                // originalValue is the full { owner, district, city, wonder,
                // capital } snapshot — unclaiming clears all of them, so undo
                // must restore all of them too (see _paintUnownedAt).
                field      = originalValue;
                apiPayload = originalValue;
            } else if (batch.type === 'region') {
                field      = { region: originalValue };
                apiPayload = { region: originalValue };
            } else if (batch.type === 'route') {
                field      = { route: originalValue };
                apiPayload = { route: originalValue };
            } else if (batch.type === 'node') {
                field      = { node: originalValue };
                apiPayload = { node: originalValue };
            }
            const newTile = { ...existing, ...field };
            this.tiles.set(key, newTile);
            if (this._editMode) {
                if (this._pendingEdits.has(key)) {
                    this._pendingEdits.get(key).after = newTile;
                }
            } else {
                fetch(`/api/hex-map/tile/${q}/${r}`, {
                    method:  'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body:    JSON.stringify(apiPayload),
                }).catch(() => {});
            }
        }
        if (this._editMode) {
            this.canvas.dispatchEvent(new CustomEvent('hexmap:editchange', { bubbles: true }));
        }
        if (batch.type === 'terrain') this._scheduleTerrainRebuild();
        if (batch.type === 'nation' || batch.type === 'unown') this._computeNationLabels(); this._computeRegionLabels();
        this.render();
    }

    async _paintAt(screenX, screenY) {
        if (!this.isAdmin && !this._editMode) return;
        const rect  = this.canvas.getBoundingClientRect();
        const world = this._screenToWorld(screenX - rect.left, screenY - rect.top);
        const { q, r } = this._pixelToAxial(world.x, world.y);
        // Freeze the exact numbers at the moment of painting for diagnostics —
        // separate from a live hover readout, which can drift from the actual
        // click position if the mouse moves at all afterward (e.g. settling
        // before a screenshot is taken).
        this.canvas.dispatchEvent(new CustomEvent('hexmap:paintdebug', {
            bubbles: true,
            detail: { sx: screenX - rect.left, sy: screenY - rect.top, worldX: world.x, worldY: world.y, q, r },
        }));
        const col = q; const row = r + Math.floor(q / 2);
        if (col < 0 || col >= this.cols || row < 0 || row >= this.rows) return;
        const key = `${q},${r}`;
        if (key === this._lastPainted) return;
        this._lastPainted = key;

        const rawExisting = this.tiles.get(key);
        const existing    = rawExisting || { q, r };

        if (this.paintMode) {
            const terrain = this.paintMode;
            if (this._currentUndoBatch && !this._currentUndoBatch.tiles.has(key))
                this._currentUndoBatch.tiles.set(key, existing.terrain || 'disconnected');
            const newTile = { ...existing, terrain };
            this.tiles.set(key, newTile);
            this._scheduleTerrainRebuild();
            this.render();
            if (this._editMode) {
                this._recordPendingEdit(key, rawExisting, newTile);
            } else {
                await fetch(`/api/hex-map/tile/${q}/${r}`, {
                    method:  'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body:    JSON.stringify({ terrain }),
                }).catch(() => {});
            }
        } else if (this.paintNationMode) {
            const owner = this.paintNationMode === '__unowned__' ? null : this.paintNationMode;
            if (owner && this.forbiddenTiles.has(key)) {
                this._showPaintError('This tile cannot be claimed: it violates a territory restriction.');
                return;
            }
            if (this._currentUndoBatch && !this._currentUndoBatch.tiles.has(key))
                this._currentUndoBatch.tiles.set(key, existing.owner || null);
            const newTile = { ...existing, owner };
            this.tiles.set(key, newTile);
            // Remove the stale overlay immediately — the rAF will recompute fully.
            this._outOfRangeTiles.delete(key);
            this._computeNationLabels(); this._computeRegionLabels();
            this._scheduleAdminRangeUpdate(existing?.owner ?? null, owner);
            this.render();
            if (this._editMode) {
                this._recordPendingEdit(key, rawExisting, newTile);
            } else {
                let resp;
                try {
                    resp = await fetch(`/api/hex-map/tile/${q}/${r}`, {
                        method:  'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body:    JSON.stringify({ owner }),
                    });
                } catch (_) { resp = null; }
                if (resp && !resp.ok) {
                    if (this._currentUndoBatch) this._currentUndoBatch.tiles.delete(key);
                    this.tiles.set(key, existing);
                    this._outOfRangeTiles.delete(key);
                    this._computeNationLabels(); this._computeRegionLabels();
                    this._scheduleAdminRangeUpdate(owner, existing?.owner ?? null);
                    this.render();
                    const data = await resp.json().catch(() => ({}));
                    this._showPaintError(data.error || 'This tile cannot be claimed.');
                }
            }
        } else if (this.paintRegionMode) {
            const region = this.paintRegionMode === '__unregioned__' ? null : this.paintRegionMode;
            if (this._currentUndoBatch && !this._currentUndoBatch.tiles.has(key))
                this._currentUndoBatch.tiles.set(key, existing.region || null);
            const newTile = { ...existing, region };
            this.tiles.set(key, newTile);
            this.render();
            if (this._editMode) {
                this._recordPendingEdit(key, rawExisting, newTile);
            } else {
                let resp;
                try {
                    resp = await fetch(`/api/hex-map/tile/${q}/${r}`, {
                        method:  'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body:    JSON.stringify({ region }),
                    });
                } catch (_) { resp = null; }
                if (resp && !resp.ok) {
                    if (this._currentUndoBatch) this._currentUndoBatch.tiles.delete(key);
                    this.tiles.set(key, existing);
                    this.render();
                    const data = await resp.json().catch(() => ({}));
                    this._showPaintError(data.error || 'Could not set region on this tile.');
                }
            }
        } else if (this.paintRouteMode) {
            const route = this.paintRouteMode.erase ? null
                : { owner: this.paintRouteMode.owner, tier: this.paintRouteMode.tier };
            if (route) {
                const terrain = existing.terrain || 'disconnected';
                const blocked12 = new Set(['hazardous_land','hazardous_water','mountain','deep_water']);
                const blocked3  = new Set(['deep_water']);
                const blocked   = route.tier === 3 ? blocked3 : blocked12;
                if (blocked.has(terrain)) {
                    // Counted (not just flashed) because a drag-paint across mixed
                    // terrain can silently skip several tiles in a row — the single
                    // fading error line is easy to miss mid-drag. _finalizeUndoBatch
                    // turns this into one aggregated summary once the drag ends.
                    this._paintBlockedCount = (this._paintBlockedCount || 0) + 1;
                    this._showPaintError(`Tier ${route.tier} routes cannot be built on ${TERRAIN_NAMES[terrain] || terrain} terrain.`);
                    return;
                }
            }
            if (this._currentUndoBatch && !this._currentUndoBatch.tiles.has(key))
                this._currentUndoBatch.tiles.set(key, existing.route || null);
            const newTile = { ...existing, route };
            this.tiles.set(key, newTile);
            this.render();
            if (this._editMode) {
                this._recordPendingEdit(key, rawExisting, newTile);
            } else {
                let resp;
                try {
                    resp = await fetch(`/api/hex-map/tile/${q}/${r}`, {
                        method:  'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body:    JSON.stringify({ route }),
                    });
                } catch (_) { resp = null; }
                if (resp && !resp.ok) {
                    if (this._currentUndoBatch) this._currentUndoBatch.tiles.delete(key);
                    this.tiles.set(key, existing);
                    this.render();
                    const data = await resp.json().catch(() => ({}));
                    this._showPaintError(data.error || 'Could not set route on this tile.');
                }
            }
        } else if (this.paintNodeMode) {
            const node = this.paintNodeMode === '__erase__'
                ? null
                : { resource_type: this.paintNodeMode, type: 'resource' };
            if (this._currentUndoBatch && !this._currentUndoBatch.tiles.has(key))
                this._currentUndoBatch.tiles.set(key, existing.node || null);
            const newTile = { ...existing, node };
            this.tiles.set(key, newTile);
            this.render();
            if (this._editMode) {
                this._recordPendingEdit(key, rawExisting, newTile);
            } else {
                let resp;
                try {
                    resp = await fetch(`/api/hex-map/tile/${q}/${r}`, {
                        method:  'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body:    JSON.stringify({ node }),
                    });
                } catch (_) { resp = null; }
                if (resp && !resp.ok) {
                    if (this._currentUndoBatch) this._currentUndoBatch.tiles.delete(key);
                    this.tiles.set(key, existing);
                    this.render();
                    const data = await resp.json().catch(() => ({}));
                    this._showPaintError(data.error || 'Could not set node on this tile.');
                }
            }
        }
    }

    async _paintUnownedAt(screenX, screenY) {
        if (!this.isAdmin && !this._editMode) return;
        const rect  = this.canvas.getBoundingClientRect();
        const world = this._screenToWorld(screenX - rect.left, screenY - rect.top);
        const { q, r } = this._pixelToAxial(world.x, world.y);
        const col = q, row = r + Math.floor(q / 2);
        if (col < 0 || col >= this.cols || row < 0 || row >= this.rows) return;
        const key = `${q},${r}`;
        if (key === this._lastPainted) return;
        this._lastPainted = key;
        const rawExisting = this.tiles.get(key);
        const existing    = rawExisting || { q, r };
        if (this._currentUndoBatch && !this._currentUndoBatch.tiles.has(key)) {
            // Store everything unclaiming is about to clear (not just owner) so
            // undo can restore it — see the clear below for why these go together.
            this._currentUndoBatch.tiles.set(key, {
                owner:    existing.owner    || null,
                district: existing.district || null,
                city:     existing.city     || null,
                wonder:   existing.wonder   || null,
                capital:  existing.capital  || false,
            });
        }
        // Unclaiming abandons anything built on the tile — a district/city/
        // wonder/capital can't legitimately belong to no one. Without this,
        // the tile ends up ownerless but still carrying another nation's
        // district, which the map's visibility check treats as "nothing
        // private to hide" and shows to every viewer regardless of their
        // actual visibility into that nation (see _canSeePrivate).
        const newTile = { ...existing, owner: null, district: null, city: null, wonder: null, capital: false };
        this.tiles.set(key, newTile);
        this._computeNationLabels(); this._computeRegionLabels();
        this.render();
        if (this._editMode) {
            this._recordPendingEdit(key, rawExisting, newTile);
        } else {
            await fetch(`/api/hex-map/tile/${q}/${r}`, {
                method:  'POST',
                headers: { 'Content-Type': 'application/json' },
                body:    JSON.stringify({ owner: null, district: null, city: null, wonder: null, capital: false }),
            }).catch(() => {});
        }
    }

    _onWheel(e) {
        e.preventDefault();
        if (this._capturingImage) return;
        const rect    = this.canvas.getBoundingClientRect();
        const mx = e.clientX - rect.left, my = e.clientY - rect.top;
        const factor  = e.deltaY < 0 ? 1.12 : 1 / 1.12;
        this._zoomAround(mx, my, factor);
    }

    _onTouchStart(e) {
        e.preventDefault();
        if (this._capturingImage) return;
        if (e.touches.length === 1) {
            const t = e.touches[0];
            this._lastTouch = { x: t.clientX, y: t.clientY };
            this._onDown(t.clientX, t.clientY);
        } else if (e.touches.length === 2) {
            // A second finger landed mid-gesture — finalize whatever the
            // first finger was doing (pan or paint) before starting the pinch.
            if (this._painting) {
                this._painting    = false;
                this._lastPainted = null;
                this._finalizeUndoBatch();
            }
            this.isDragging  = false;
            this._touchMulti = true;
            this._pinchDist  = this._dist2(e.touches);
        }
    }

    _onTouchMove(e) {
        e.preventDefault();
        if (e.touches.length === 1 && (this.isDragging || this._painting)) {
            const t = e.touches[0];
            this._lastTouch = { x: t.clientX, y: t.clientY };
            this._onMove(t.clientX, t.clientY);
        } else if (e.touches.length === 2 && this._pinchDist !== null) {
            const dist   = this._dist2(e.touches);
            const rect   = this.canvas.getBoundingClientRect();
            const mx     = (e.touches[0].clientX + e.touches[1].clientX) / 2 - rect.left;
            const my     = (e.touches[0].clientY + e.touches[1].clientY) / 2 - rect.top;
            this._zoomAround(mx, my, dist / this._pinchDist);
            this._pinchDist = dist;
        }
    }

    _onTouchEnd(e) {
        if (e.touches.length === 0) {
            this._pinchDist = null;
            if (this._touchMulti) {
                // The gesture was a pinch/multi-touch — no tap-to-select and
                // no single-finger pan/paint was in flight to finalize.
                this._touchMulti = false;
                this.isDragging  = false;
            } else {
                // Single-finger gesture ending: this finalizes a pan (opening
                // tile details on a tap via _onUp -> _onClickWorld when the
                // finger never moved) and finalizes any in-progress paint
                // undo batch — mirroring the mouseup handler in _bindEvents.
                this._onUp(this._lastTouch.x, this._lastTouch.y);
            }
        } else if (e.touches.length === 1) {
            // Going from 2 touches down to 1 (pinch -> pan): restart panning
            // from the remaining finger without treating it as a tap.
            const t = e.touches[0];
            this._pinchDist  = null;
            this._touchMulti = false;
            this._lastTouch  = { x: t.clientX, y: t.clientY };
            this.isDragging  = true;
            this.hasMoved    = true;
            this.dragStart   = { x: t.clientX, y: t.clientY };
            this.panStart    = { x: this.panX, y: this.panY };
        }
    }

    _onTouchCancel() {
        // Mirror the mouseleave cleanup — an interrupted touch (e.g. an
        // incoming call, OS gesture) must not leave paint/drag state stuck.
        this.isDragging  = false;
        this._painting   = false;
        this._pinchDist  = null;
        this._touchMulti = false;
        this._finalizeUndoBatch();
        this._updateCursor();
    }

    _dist2(touches) {
        return Math.hypot(
            touches[0].clientX - touches[1].clientX,
            touches[0].clientY - touches[1].clientY,
        );
    }

    // -----------------------------------------------------------------------
    // Click / tile selection
    // -----------------------------------------------------------------------

    _onClickWorld(screenX, screenY) {
        const rect  = this.canvas.getBoundingClientRect();
        const world = this._screenToWorld(screenX - rect.left, screenY - rect.top);
        const { q, r } = this._pixelToAxial(world.x, world.y);

        const col = q; const row = r + Math.floor(q / 2);
        if (this.portalLinkMode && col >= 0 && col < this.cols && row >= 0 && row < this.rows) {
            this._handlePortalLinkPick(q, r);
            return;
        }
        if (col >= 0 && col < this.cols && row >= 0 && row < this.rows) {
            this.selectedTile = { q, r };
            this._showDetails(q, r);
            // Update overlay if active and clicked tile has an owner
            if (this._overlayActive()) {
                const tile = this.tiles.get(`${q},${r}`);
                const owner = tile && tile.owner;
                if (owner && owner !== this._overlayNation) {
                    this._loadOverlay(owner);
                }
            }
        } else {
            this.selectedTile = null;
            this._clearDetails();
        }
        this.render();
    }

    /** Portal Link tool: records the first click, then resolves the pair on
     * the second. Mirrors the "Link to" coordinate field's two accepted
     * contexts (direct edit vs. batch edit mode) but driven by clicks
     * instead of typed coordinates. */
    _handlePortalLinkPick(q, r) {
        if (!this.isAdmin && !this._editMode) return;  // same gate _paintAt uses
        if (!this._portalLinkFirst) {
            this._portalLinkFirst = { q, r };
            this._showPaintError(`Portal link: picked (${q}, ${r}) — click the second tile to link it.`, 8000);
            this.render();
            return;
        }
        const first = this._portalLinkFirst;
        this._portalLinkFirst = null;
        if (first.q === q && first.r === r) {
            this._showPaintError('A portal cannot be linked to itself — pick a different second tile.');
            this.render();
            return;
        }
        this._linkPortalPair(first.q, first.r, q, r);
    }

    async _linkPortalPair(q1, r1, q2, r2) {
        if (this._editMode) {
            await this._ensurePortalList();

            const genPairId = () => {
                if (window.crypto && crypto.randomUUID) return crypto.randomUUID().replace(/-/g, '').slice(0, 8);
                return Math.random().toString(16).slice(2, 10);
            };
            const findPartner = (q, r) => {
                const entry = (this._portalList || []).find(p => Number(p.q) === q && Number(p.r) === r);
                return entry && entry.partner ? entry.partner : null;
            };
            // Release whichever OLD partner each side of the new pair had —
            // a tile can only ever have one partner at a time (mirrors
            // _resolve_portal_link's _clear_partner_of on the server, which
            // never runs at all for a batch submission, so this queues the
            // equivalent pending edit(s) up front instead).
            const clear = (q, r, newPartnerQ, newPartnerR) => {
                const partner = findPartner(q, r);
                if (!partner || (partner.q === newPartnerQ && partner.r === newPartnerR)) return null;
                const pKey = `${partner.q},${partner.r}`;
                const rawOld = this.tiles.get(pKey);
                const newTile = { ...(rawOld || { q: partner.q, r: partner.r }), portal: null };
                this.tiles.set(pKey, newTile);
                this._recordPendingEdit(pKey, rawOld, newTile);
                return partner;
            };
            const oldPartner1 = clear(q1, r1, q2, r2);
            const oldPartner2 = clear(q2, r2, q1, r1);

            const newPairId = genPairId();
            const key1 = `${q1},${r1}`, key2 = `${q2},${r2}`;
            const raw1 = this.tiles.get(key1), raw2 = this.tiles.get(key2);
            const new1 = { ...(raw1 || { q: q1, r: r1 }), portal: { pair_id: newPairId } };
            const new2 = { ...(raw2 || { q: q2, r: r2 }), portal: { pair_id: newPairId } };
            this.tiles.set(key1, new1);
            this.tiles.set(key2, new2);
            this._recordPendingEdit(key1, raw1, new1);
            this._recordPendingEdit(key2, raw2, new2);

            // Keep our local view of existing pairings in sync so a SECOND
            // link made later in the same batch session (before submitting)
            // resolves old partners against this change, not a stale snapshot.
            if (this._portalList) {
                const stale = new Set([`${q1},${r1}`, `${q2},${r2}`]);
                if (oldPartner1) stale.add(`${oldPartner1.q},${oldPartner1.r}`);
                if (oldPartner2) stale.add(`${oldPartner2.q},${oldPartner2.r}`);
                this._portalList = this._portalList.filter(p => !stale.has(`${Number(p.q)},${Number(p.r)}`));
                this._portalList.push({ q: q1, r: r1, pair_id: newPairId, partner: { q: q2, r: r2 } });
                this._portalList.push({ q: q2, r: r2, pair_id: newPairId, partner: { q: q1, r: r1 } });
            }

            this._showPaintError(`Portal linked: (${q1}, ${r1}) ↔ (${q2}, ${r2}) — queued, not yet saved.`, 6000);
            this.render();
            return;
        }

        if (!this.isAdmin) return;
        try {
            const resp = await fetch(`/api/hex-map/tile/${q1}/${r1}`, {
                method:  'POST',
                headers: { 'Content-Type': 'application/json' },
                body:    JSON.stringify({ portal: { link_to: { q: q2, r: r2 } } }),
            });
            if (!resp.ok) {
                const data = await resp.json().catch(() => ({}));
                this._showPaintError(data.error || `Link failed (HTTP ${resp.status}).`);
                return;
            }
            // Full reload rather than merging the request payload into
            // this.tiles: the server resolves {link_to} into the actual
            // {pair_id} shape (and may clear a stale old partner elsewhere
            // on the map), so only a fresh fetch is guaranteed accurate.
            this._portalList = null;
            await this.loadTiles(null);
            this._showDetails(q1, r1);
            this._showPaintError(`Portal linked: (${q1}, ${r1}) ↔ (${q2}, ${r2}).`, 5000);
        } catch (err) {
            this._showPaintError(`Link failed: ${err.message}`);
        }
    }

    // -----------------------------------------------------------------------
    // Detail panel
    // -----------------------------------------------------------------------

    _showDetails(q, r) {
        const tile = this.tiles.get(`${q},${r}`);
        const offsetRow = r + Math.floor(q / 2);

        let html = `<h4 class="hex-detail-title">Tile — col ${q}, row ${offsetRow}</h4>`;
        html += `<div class="hex-detail-coords">Axial q=${q}, r=${r}</div>`;

        if (tile) {
            const t = tile.terrain || 'disconnected';
            html += row('Terrain', TERRAIN_NAMES[t] || t);

            if (tile.owner) {
                html += row('Owner', `<a href="/nations/item/${encodeURIComponent(tile.owner)}" target="_blank">${_esc(tile.owner)}</a>`);
            } else {
                html += row('Owner', '<em>None</em>');
            }

            const adminDbg = this._adminDistData.get(`${q},${r}`);
            if (adminDbg && this._canSeePrivate(tile.owner)) {
                let dbgVal;
                if (adminDbg.isSource) {
                    dbgVal = `<span style="color:#8f8">source tile</span> (limit ${adminDbg.limit})`;
                } else if (!isFinite(adminDbg.entrance)) {
                    dbgVal = `<span style="color:#f88">unreachable</span> (limit ${adminDbg.limit})`;
                } else {
                    const color = adminDbg.inRange ? '#8f8' : '#f88';
                    const label = adminDbg.inRange ? '✓ in range' : '✗ out of range';
                    dbgVal = `<span style="color:${color}">${adminDbg.entrance} / ${adminDbg.limit} — ${label}</span>`
                           + ` <span style="color:#888">(entry cost ${adminDbg.tileCost}, total dist ${adminDbg.dist})</span>`;
                }
                html += row('Admin dist', dbgVal);
            }

            if (tile.city) {
                const cityLabel = `${_esc(tile.city.name || '')} <em>(${_esc(tile.city.type || '')})</em>`;
                const cityLink  = tile.owner
                    ? `<a href="/nations/item/${encodeURIComponent(tile.owner)}" target="_blank">${cityLabel}</a>`
                    : cityLabel;
                html += row('City', cityLink);
            }
            if (tile.district) {
                const distLabel = _esc(tile.district.type || '') + (tile.district.imperial ? ' <em>(imperial)</em>' : '');
                const distLink  = tile.owner
                    ? `<a href="/nations/item/${encodeURIComponent(tile.owner)}" target="_blank">${distLabel}</a>`
                    : distLabel;
                html += row('District', distLink);
            }
            if (tile.wonder) {
                const wLabel = _esc(tile.wonder.name || '');
                const wLink  = tile.wonder.name
                    ? `<a href="/wonders/item/${encodeURIComponent(tile.wonder.name)}" target="_blank">${wLabel}</a>`
                    : wLabel;
                html += row('Wonder', wLink);
            }
            if (tile.bandit_camp) {
                const bc = tile.bandit_camp;
                html += row('Bandit Camp', `${_esc(bc.name || 'Unnamed')} — Tier ${bc.tier || '?'}${bc.market ? ' (' + _esc(bc.market) + ')' : ''}`);
            }
            if (tile.region) {
                html += row('Region', _esc(tile.region));
            }
            if (tile.capital) {
                html += row('Capital', '★ Yes');
            }
            if (tile.node) {
                const nd   = tile.node;
                const rKey = nd.resource_type || nd.value || nd.type;
                html += row('Node', _esc(RESOURCE_NAME[rKey] || rKey || nd.type || ''));
            }
            if (tile.route && tile.route.owner) {
                const routeOwnerHtml = `<a href="/nations/item/${encodeURIComponent(tile.route.owner)}" target="_blank">${_esc(tile.route.owner)}</a>`;
                html += row('Route Owner', routeOwnerHtml);
                html += row('Route Tier', `Tier ${tile.route.tier || '?'}`);
            }
            // Admins also get the edit form outside batch edit mode — this is
            // the "direct edit mode" the portal save check (below, in the
            // Save button handler) tells the user to switch to; without this,
            // that instruction had nowhere to send them, since the form only
            // ever rendered while _editMode (batch mode) was on, and portal
            // saves are unconditionally refused in batch mode.
            if (this._editMode || this.isAdmin) html += this._buildEditForm(q, r, tile);
        } else {
            html += `<div class="hex-detail-empty">Empty tile (no data)</div>`;
            if (this._editMode || this.isAdmin) html += this._buildEditForm(q, r, {});
        }

        this.detailPanel.innerHTML = html;
        if (this._editMode || this.isAdmin) this._bindEditForm(q, r);

        // On mobile, tile details live in a bottom sheet over the map rather
        // than a sidebar that stacks below the (often off-screen) canvas.
        // Desktop layout is untouched — .sheet-open only matters under the
        // max-width:768px media query in styles.css.
        if (window.matchMedia('(max-width: 768px)').matches) {
            this.detailPanel.closest('.hex-map-sidebar')?.classList.add('sheet-open');
        }
    }

    _clearDetails() {
        this.detailPanel.innerHTML = '<p class="hex-detail-placeholder">Click a tile to view details</p>';
        this.detailPanel.closest('.hex-map-sidebar')?.classList.remove('sheet-open');
    }

    // -----------------------------------------------------------------------
    // Admin edit form
    // -----------------------------------------------------------------------

    _buildEditForm(q, r, tile) {
        const tv   = tile.terrain || 'disconnected';
        const own  = tile.owner   || '';
        const rKey = tile.node ? (tile.node.resource_type || tile.node.value || '') : '';

        // Current placement IDs (may be absent on old tiles that predate this system)
        const curCityId   = tile.city     ? (tile.city.id     || '') : '';
        const curDistId   = tile.district ? (tile.district.id || '') : '';
        const curWonderId = tile.wonder   ? (tile.wonder.id   || '') : '';

        const terr = TERRAIN_OPTIONS.map(k =>
            `<option value="${k}"${k===tv?' selected':''}>${TERRAIN_NAMES[k]||k}</option>`).join('');

        const resOpts = ALL_RESOURCES.map(res => {
            const cat = LUXURY_KEYS.has(res.key) ? ' (luxury)' : '';
            return `<option value="${res.key}"${res.key===rKey?' selected':''}>${res.name}${cat}</option>`;
        }).join('');

        const isCapital    = tile.capital ? 'checked' : '';

        // Resolved synchronously from the already-loaded tile map (not the
        // async /api/hex-map/portal-list fetch) so the "Link to" field's
        // default value is correct even if that fetch hasn't resolved yet —
        // the fetch is only used for the datalist's autocomplete suggestions.
        const curPortalPairId = tile.portal?.pair_id || '';
        let curPortalPartnerCoord = '';
        if (curPortalPairId) {
            const selfKey = `${q},${r}`;
            for (const [k, t] of this.tiles) {
                if (k === selfKey) continue;
                if (t?.portal?.pair_id === curPortalPairId) { curPortalPartnerCoord = k; break; }
            }
        }
        const curRouteOwner = tile.route?.owner || '';
        const curRouteTier  = tile.route?.tier  || '';
        const routeTierOpts = [1,2,3].map(t =>
            `<option value="${t}"${t==curRouteTier?' selected':''}>${t}</option>`
        ).join('');

        return `
<details class="hex-edit-details" id="hex-edit-${q}-${r}">
  <summary>Edit Tile</summary>
  <div class="hex-edit-body">
    <label>Terrain<select name="terrain">${terr}</select></label>
    <label>Owner
      <input name="owner" type="text" value="${_esc(own)}" placeholder="Nation name"
             list="nation-datalist-${q}-${r}" autocomplete="off">
      <datalist id="nation-datalist-${q}-${r}"></datalist>
    </label>
    <label style="display:flex;align-items:center;gap:6px;cursor:pointer;">
      <input type="checkbox" name="capital" ${isCapital}> Capital
    </label>
    <fieldset><legend>Node</legend>
      <label>Resource<select name="node_resource"><option value="">None</option>${resOpts}</select></label>
    </fieldset>
    <fieldset><legend>Portal</legend>
      <label>Link to (q,r)
        <input name="portal_link_to" type="text" value="${_esc(curPortalPartnerCoord)}"
               placeholder="e.g. 83,11" list="portal-datalist-${q}-${r}" autocomplete="off">
        <datalist id="portal-datalist-${q}-${r}"></datalist>
      </label>
      <small class="hex-portal-status"></small>
    </fieldset>
    <fieldset><legend>Route</legend>
      <label>Owner
        <input name="route_owner" type="text" value="${_esc(curRouteOwner)}" placeholder="Nation name"
               list="route-nation-datalist-${q}-${r}" autocomplete="off">
        <datalist id="route-nation-datalist-${q}-${r}"></datalist>
      </label>
      <label>Tier<select name="route_tier"><option value="">None</option>${routeTierOpts}</select></label>
    </fieldset>
    <fieldset><legend>City</legend>
      <select name="city_id" data-current="${_esc(curCityId)}">
        <option value="">Loading…</option>
      </select>
      <div class="hex-quick-add-city" style="display:none">
        <label>Name<input name="new_city_name" type="text" placeholder="City name"></label>
        <label>Type<select name="new_city_type">
          ${(this._cityTypes || []).map(ct =>
            `<option value="${_esc(ct.key)}">${_esc(ct.name)}</option>`
          ).join('')}
        </select></label>
        <button type="button" class="btn hex-create-city-btn">Create</button>
      </div>
    </fieldset>
    <fieldset><legend>District</legend>
      <select name="district_id" data-current="${_esc(curDistId)}">
        <option value="">Loading…</option>
      </select>
    </fieldset>
    <fieldset><legend>Wonder</legend>
      <select name="wonder_id" data-current="${_esc(curWonderId)}">
        <option value="">Loading…</option>
      </select>
    </fieldset>
    <fieldset><legend>Bandit Camp</legend>
      <label>Name<input name="bandit_name" type="text" value="${_esc(tile.bandit_camp?.name || '')}" placeholder="Camp name"></label>
      <label>Tier<select name="bandit_tier">
        <option value="">None</option>
        ${[1,2,3,4,5].map(t => `<option value="${t}"${t==(tile.bandit_camp?.tier||0)?' selected':''}>${t}</option>`).join('')}
      </select></label>
      <label>Market<select name="bandit_market" data-current="${_esc(tile.bandit_camp?.market || '')}">
        <option value="">Loading…</option>
      </select></label>
    </fieldset>
    <button type="button" class="hex-save-btn btn" data-q="${q}" data-r="${r}">Save</button>
  </div>
</details>`;
    }

    async _ensureNationList() {
        if (this._nationList) {
            // List cached — re-populate nation maps if they were reset (e.g. loadTiles)
            if (this.nationAdmin.size === 0) {
                for (const n of this._nationList) {
                    this.nationAdmin.set(n.name, n.admin || 1);
                    this.nationNomadic.set(n.name, !!n.nomadic);
                }
            }
            return;
        }
        try {
            const resp = await fetch('/api/hex-map/nation-list');
            this._nationList = (await resp.json()).nations || [];
            this._nationOverlords = {};
            for (const n of this._nationList) {
                if (n.overlord) this._nationOverlords[n.name] = n.overlord;
                this.nationAdmin.set(n.name, n.admin || 1);
                this.nationNomadic.set(n.name, !!n.nomadic);
            }
        } catch (_) { this._nationList = []; }
    }

    // Queue nations for a scoped admin-range recompute on the next animation frame.
    // Multiple paints in the same frame are batched into one Dijkstra pass.
    _scheduleAdminRangeUpdate(oldOwner, newOwner) {
        if (oldOwner) this._pendingAdminNations.add(oldOwner);
        if (newOwner) this._pendingAdminNations.add(newOwner);
        if (this._adminRangeUpdateSched) return;
        this._adminRangeUpdateSched = true;
        requestAnimationFrame(() => {
            this._adminRangeUpdateSched = false;
            const nations = this._pendingAdminNations;
            this._pendingAdminNations = new Set();
            if (nations.size > 0) {
                this._computeAllAdminRanges(nations);
                this.render();
            }
        });
    }

    // targetNations: optional Set of nation names — if provided, only those nations are
    // recomputed and their previous entries are cleared.  Pass null for a full rebuild.
    _computeAllAdminRanges(targetNations = null) {
        if (targetNations === null) {
            this._outOfRangeTiles = new Set();
            this._adminDistData   = new Map();
        } else {
            // Incremental: evict any key previously computed for the affected nations.
            // Use _adminDistData as the source of truth (covers tiles that changed owner or
            // became unowned since the last full compute).
            for (const [key, tile] of this.tiles) {
                if (tile.owner && targetNations.has(tile.owner)) {
                    this._outOfRangeTiles.delete(key);
                    this._adminDistData.delete(key);
                }
            }
            // Also evict keys that are in the range data but no longer owned (painted unowned).
            for (const [key] of this._adminDistData) {
                const tile = this.tiles.get(key);
                if (!tile || !tile.owner) {
                    this._outOfRangeTiles.delete(key);
                    this._adminDistData.delete(key);
                }
            }
        }
        if (!this.nationAdmin || this.nationAdmin.size === 0) return;

        // Build portal map: pair_id → [{q,r,key,terrain}] for all portal tiles on the map.
        const portalMap = new Map();
        for (const [key, tile] of this.tiles) {
            const pairId = tile.portal?.pair_id;
            if (!pairId) continue;
            if (!portalMap.has(pairId)) portalMap.set(pairId, []);
            portalMap.get(pairId).push({ q: tile.q, r: tile.r, key, terrain: tile.terrain || 'disconnected' });
        }

        // Group owned tiles by nation, tracking capital and building flags.
        // When targetNations is provided, skip all other nations.
        const nationTiles = new Map();
        for (const [key, tile] of this.tiles) {
            if (!tile.owner) continue;
            if (targetNations !== null && !targetNations.has(tile.owner)) continue;
            if (!nationTiles.has(tile.owner)) nationTiles.set(tile.owner, []);
            nationTiles.get(tile.owner).push({
                q: tile.q, r: tile.r, key,
                terrain: tile.terrain || 'disconnected',
                hasBuilding: !!(tile.city || tile.district || tile.wonder),
                isCapital: !!tile.capital,
                routeTier: tile.route?.tier || 0,
            });
        }

        const INF = Infinity;

        for (const [nationName, ownedTiles] of nationTiles) {
            const admin    = this.nationAdmin.get(nationName) || 1;
            const isNomadic = this.nationNomadic.get(nationName) || false;
            const limit    = admin * (isNomadic ? 8 : 4);

            // Determine sources: nomadic → capital only; non-nomadic → every
            // building tile PLUS the capital tile itself (always a source,
            // even without a building on it — not just a fallback for when
            // there are no buildings at all). Mirrors
            // compute_admin_range_out_of_range() in hex_map_helpers.py.
            let sources;
            if (isNomadic) {
                sources = ownedTiles.filter(t => t.isCapital);
            } else {
                sources = ownedTiles.filter(t => t.hasBuilding || t.isCapital);
            }

            if (sources.length === 0) {
                for (const t of ownedTiles) {
                    this._outOfRangeTiles.add(t.key);
                    this._adminDistData.set(t.key, { dist: Infinity, tileCost: 0, entrance: Infinity, limit, inRange: false, isSource: false });
                }
                continue;
            }

            const sourceKeys = new Set(sources.map(s => s.key));
            for (const s of sources) {
                this._adminDistData.set(s.key, { dist: 0, tileCost: 0, entrance: 0, limit, inRange: true, isSource: true });
            }

            // Multi-source Dijkstra — entry-cost semantics
            const dist = new Map();
            const heap = new _MinHeap();
            for (const s of sources) {
                dist.set(s.key, 0);
                heap.push([0, s.q, s.r]);
            }

            while (heap.size > 0) {
                const [d, q, r] = heap.pop();
                const key = `${q},${r}`;
                if (d > (dist.get(key) ?? INF)) continue;
                // Normal hex neighbors
                for (const [dq, dr] of _AXIAL_DIRS) {
                    const nq = q + dq, nr = r + dr;
                    const nkey = `${nq},${nr}`;
                    const ntile = this.tiles.get(nkey);
                    const terrain = ntile ? (ntile.terrain || 'disconnected') : 'disconnected';
                    let cost = TERRAIN_MOVE_COST[terrain] ?? _TERRAIN_MOVE_IMPASSABLE;
                    if (cost >= _TERRAIN_MOVE_IMPASSABLE) continue;
                    const routeTier = ntile?.route?.tier;
                    if (routeTier === 3) cost = Math.max(1, cost - 2);
                    else if (routeTier === 2) cost = Math.max(1, cost - 1);
                    const nd = d + cost;
                    if (nd < (dist.get(nkey) ?? INF)) {
                        dist.set(nkey, nd);
                        heap.push([nd, nq, nr]);
                    }
                }
                // Portal virtual neighbors — treat paired portal tiles as adjacent
                const curTile = this.tiles.get(key);
                const pPairId = curTile?.portal?.pair_id;
                if (pPairId) {
                    for (const partner of (portalMap.get(pPairId) || [])) {
                        if (partner.key === key) continue;
                        const cost = TERRAIN_MOVE_COST[partner.terrain] ?? _TERRAIN_MOVE_IMPASSABLE;
                        if (cost >= _TERRAIN_MOVE_IMPASSABLE) continue;
                        const nd = d + cost;
                        if (nd < (dist.get(partner.key) ?? INF)) {
                            dist.set(partner.key, nd);
                            heap.push([nd, partner.q, partner.r]);
                        }
                    }
                }
            }

            // A tile is in range when its full entry cost fits within the limit
            // and at least 1 movement point is available at the entrance.
            for (const t of ownedTiles) {
                if (sourceKeys.has(t.key)) continue;
                const d = dist.get(t.key) ?? INF;
                if (d === INF) {
                    this._outOfRangeTiles.add(t.key);
                    this._adminDistData.set(t.key, { dist: Infinity, tileCost: 0, entrance: Infinity, limit, inRange: false, isSource: false });
                } else {
                    let tileCost = TERRAIN_MOVE_COST[t.terrain] ?? _TERRAIN_MOVE_IMPASSABLE;
                    if (t.routeTier === 3) tileCost = Math.max(1, tileCost - 2);
                    else if (t.routeTier === 2) tileCost = Math.max(1, tileCost - 1);
                    const entrance = d - tileCost;
                    const inRange = entrance < limit;
                    if (!inRange) this._outOfRangeTiles.add(t.key);
                    this._adminDistData.set(t.key, { dist: d, tileCost, entrance, limit, inRange, isSource: false });
                }
            }
        }
    }

    async _ensureWonderList() {
        if (this._wonderList) return;
        try {
            this._wonderList = await (await fetch('/api/hex-map/wonder-list')).json();
        } catch (_) { this._wonderList = []; }
    }

    async _ensureMarketList() {
        if (this._marketList) return;
        try {
            this._marketList = await (await fetch('/api/hex-map/market-list')).json();
        } catch (_) { this._marketList = []; }
    }

    // Convenience autocomplete suggestions only — NOT the source of truth
    // for a tile's current partner (that's resolved synchronously from the
    // already-loaded this.tiles map in _buildEditForm, so the "Link to"
    // field's default value is correct even if this fetch hasn't resolved
    // yet when the admin clicks Save).
    async _ensurePortalList() {
        if (this._portalList) return;
        try {
            this._portalList = await (await fetch('/api/hex-map/portal-list')).json();
        } catch (_) { this._portalList = []; }
    }

    // Flat-top hex axial neighbors: the 6 directions adjacent to any (q, r).
    static _HEX_DIRS = [[1,0],[-1,0],[0,1],[0,-1],[1,-1],[-1,1]];

    // Compute one label per contiguous region of same-owner tiles via BFS flood-fill.
    // Returns an array so one nation with two separate landmasses gets two entries.
    _computeNationLabels() {
        // Group tile objects by owner name
        const byOwner = new Map();  // name -> Map<"q,r", tile>
        for (const [key, tile] of this.tiles) {
            if (!tile.owner) continue;
            if (!byOwner.has(tile.owner)) byOwner.set(tile.owner, new Map());
            byOwner.get(tile.owner).set(key, tile);
        }

        const labels = [];  // [{name, wx, wy, wBboxW, wBboxH, count}]
        const dirs = HexMapViewer._HEX_DIRS;

        for (const [name, tileMap] of byOwner) {
            const unvisited = new Set(tileMap.keys());

            while (unvisited.size > 0) {
                // BFS for one connected component
                const startKey = unvisited.values().next().value;
                unvisited.delete(startKey);
                const queue = [startKey];
                let sumX = 0, sumY = 0, count = 0;
                let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;

                while (queue.length > 0) {
                    const key = queue.pop();
                    const tile = tileMap.get(key);
                    const { x, y } = this._axialToPixel(tile.q, tile.r);
                    sumX += x; sumY += y; count++;
                    if (x < minX) minX = x; if (x > maxX) maxX = x;
                    if (y < minY) minY = y; if (y > maxY) maxY = y;

                    for (const [dq, dr] of dirs) {
                        const nk = `${tile.q + dq},${tile.r + dr}`;
                        if (unvisited.has(nk)) { unvisited.delete(nk); queue.push(nk); }
                    }
                }

                labels.push({
                    name,
                    wx:     sumX / count,
                    wy:     sumY / count,
                    wBboxW: maxX - minX + this.hexSize * 2,
                    wBboxH: maxY - minY + this.hexSize * 2,
                    count,
                });
            }
        }

        this._nationLabels = labels;
    }

    _computeRegionLabels() {
        const byRegion = new Map();
        for (const [key, tile] of this.tiles) {
            if (!tile.region) continue;
            if (!byRegion.has(tile.region)) byRegion.set(tile.region, new Map());
            byRegion.get(tile.region).set(key, tile);
        }

        const labels = [];
        const dirs = HexMapViewer._HEX_DIRS;

        for (const [name, tileMap] of byRegion) {
            const unvisited = new Set(tileMap.keys());

            while (unvisited.size > 0) {
                const startKey = unvisited.values().next().value;
                unvisited.delete(startKey);
                const queue = [startKey];
                let sumX = 0, sumY = 0, count = 0;
                let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;

                while (queue.length > 0) {
                    const key = queue.pop();
                    const tile = tileMap.get(key);
                    const { x, y } = this._axialToPixel(tile.q, tile.r);
                    sumX += x; sumY += y; count++;
                    if (x < minX) minX = x; if (x > maxX) maxX = x;
                    if (y < minY) minY = y; if (y > maxY) maxY = y;

                    for (const [dq, dr] of dirs) {
                        const nk = `${tile.q + dq},${tile.r + dr}`;
                        if (unvisited.has(nk)) { unvisited.delete(nk); queue.push(nk); }
                    }
                }

                labels.push({
                    name,
                    wx:     sumX / count,
                    wy:     sumY / count,
                    wBboxW: maxX - minX + this.hexSize * 2,
                    wBboxH: maxY - minY + this.hexSize * 2,
                    count,
                });
            }
        }

        this._regionLabels = labels;
    }

    _drawRegionLabels() {
        if (!this._regionLabels || !this.layers.regions) return;
        const ctx = this.ctx;
        ctx.save();
        ctx.textAlign    = 'center';
        ctx.textBaseline = 'middle';
        const vp = this._viewport();

        for (const lb of this._regionLabels) {
            const { name } = lb;
            const sx = lb.wx * this.zoom + this.panX;
            const sy = lb.wy * this.zoom + this.panY;

            if (sx < -200 || sx > vp.w + 200 ||
                sy < -200 || sy > vp.h + 200) continue;

            const bboxWScreen = lb.wBboxW * this.zoom;
            let fontSize = Math.min(bboxWScreen * 0.18, 52);
            fontSize = Math.max(fontSize, 7);

            ctx.font = `bold italic ${fontSize}px serif`;
            while (fontSize > 7 && ctx.measureText(name).width > bboxWScreen * 0.85) {
                fontSize -= 1;
                ctx.font = `bold italic ${fontSize}px serif`;
            }

            if (fontSize < 8) continue;

            ctx.shadowColor = 'rgba(0,0,0,0.75)';
            ctx.shadowBlur  = Math.max(2, fontSize * 0.25);
            ctx.fillStyle   = '#ffffff';
            ctx.font = `bold italic ${fontSize}px serif`;
            ctx.fillText(name, sx, sy);
        }

        ctx.shadowBlur = 0;
        ctx.restore();
    }

    async _loadNationBuildings(nationName) {
        if (!nationName) return { cities: [], districts: [] };
        if (this._nationBuildings[nationName]) return this._nationBuildings[nationName];
        try {
            const data = await (await fetch(`/api/hex-map/nation/${encodeURIComponent(nationName)}/buildings`)).json();
            this._nationBuildings[nationName] = data;
            return data;
        } catch (_) { return { cities: [], districts: [] }; }
    }

    _populateBuildingSelects(root, buildings, wonderList, curCityId, curDistId, curWonderId) {
        const citySelect   = root.querySelector('[name="city_id"]');
        const distSelect   = root.querySelector('[name="district_id"]');
        const wonderSelect = root.querySelector('[name="wonder_id"]');

        if (citySelect) {
            citySelect.innerHTML = '<option value="">None</option>' +
                buildings.cities.map(c => {
                    const label = `${_esc(c.name)} (${_esc(c.type)})`;
                    return `<option value="${_esc(c.id)}"${c.id===curCityId?' selected':''}>${label}</option>`;
                }).join('') +
                '<option value="__new__">+ Add New City</option>';
            // Keep current value even if it's from a different nation (e.g. captured territory)
            if (curCityId && !buildings.cities.find(c => c.id === curCityId)) {
                citySelect.insertAdjacentHTML('beforeend',
                    `<option value="${_esc(curCityId)}" selected>[current — not in owner's list]</option>`);
            }
            const quickAddDiv = root.querySelector('.hex-quick-add-city');
            if (quickAddDiv) {
                citySelect.addEventListener('change', () => {
                    quickAddDiv.style.display = citySelect.value === '__new__' ? '' : 'none';
                });
            }
        }

        if (distSelect) {
            const namedDistricts = buildings.districts.filter(d => d.display_name || d.type || d.def_key);
            distSelect.innerHTML = '<option value="">None</option>' +
                namedDistricts.map(d => {
                    const name = d.display_name || d.type || d.def_key;
                    const suffix = d.imperial ? ' (imperial)' : '';
                    return `<option value="${_esc(d.id)}"${d.id===curDistId?' selected':''}>${_esc(name)}${suffix}</option>`;
                }).join('');
            if (curDistId && !namedDistricts.find(d => d.id === curDistId)) {
                distSelect.insertAdjacentHTML('beforeend',
                    `<option value="${_esc(curDistId)}" selected>[current — not in owner's list]</option>`);
            }
        }

        if (wonderSelect) {
            const wonders = Array.isArray(wonderList) ? wonderList : [];
            wonderSelect.innerHTML = '<option value="">None</option>' +
                wonders.map(w => {
                    const label = w.owner_nation ? `${_esc(w.name)} (${_esc(w.owner_nation)})` : _esc(w.name);
                    return `<option value="${_esc(w.id)}"${w.id===curWonderId?' selected':''}>${label}</option>`;
                }).join('');
        }
    }

    _bindEditForm(q, r) {
        const root = document.getElementById(`hex-edit-${q}-${r}`);
        if (!root) return;

        const ownerInput   = root.querySelector('[name="owner"]');
        const citySelect   = root.querySelector('[name="city_id"]');
        const distSelect   = root.querySelector('[name="district_id"]');
        const curCityId    = citySelect?.dataset.current  || '';
        const curDistId    = distSelect?.dataset.current  || '';
        const curWonderId  = root.querySelector('[name="wonder_id"]')?.dataset.current || '';

        // Populate nation datalists (owner + route owner)
        this._ensureNationList().then(() => {
            if (!this._nationList) return;
            const opts = this._nationList.map(n => `<option value="${_esc(n.name)}">`).join('');
            const dl  = root.querySelector(`#nation-datalist-${q}-${r}`);
            const rdl = root.querySelector(`#route-nation-datalist-${q}-${r}`);
            if (dl)  dl.innerHTML  = opts;
            if (rdl) rdl.innerHTML = opts;
        });

        // Populate building selects for current owner
        const refreshBuildings = async (ownerName) => {
            const [buildings, wonderList] = await Promise.all([
                this._loadNationBuildings(ownerName),
                this._ensureWonderList().then(() => this._wonderList),
            ]);
            this._populateBuildingSelects(root, buildings, wonderList, curCityId, curDistId, curWonderId);
        };

        refreshBuildings(ownerInput?.value?.trim() || '');

        // Quick-add city button
        const createCityBtn = root.querySelector('.hex-create-city-btn');
        if (createCityBtn) {
            createCityBtn.addEventListener('click', async () => {
                const owner = ownerInput?.value?.trim();
                if (!owner) { this._showPaintError('Set an owner before adding a city.'); return; }
                const name = root.querySelector('[name="new_city_name"]')?.value?.trim();
                const type = root.querySelector('[name="new_city_type"]')?.value;
                if (!name) { this._showPaintError('City name is required.'); return; }
                try {
                    const resp = await fetch(`/api/hex-map/nation/${encodeURIComponent(owner)}/quick-add-city`, {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ name, type }),
                    });
                    const result = await resp.json();
                    if (!resp.ok) { this._showPaintError(result.error || 'Failed to create city'); return; }
                    const newCity = result.city;
                    delete this._nationBuildings[owner];
                    const buildings = await this._loadNationBuildings(owner);
                    const wonderList = this._wonderList || [];
                    this._populateBuildingSelects(root, buildings, wonderList, newCity.id, curDistId, curWonderId);
                    root.querySelector('.hex-quick-add-city').style.display = 'none';
                    root.querySelector('[name="new_city_name"]').value = '';
                } catch (e) { this._showPaintError('Error creating city: ' + e.message); }
            });
        }

        // Populate market select for bandit camp
        const banditMarketSel = root.querySelector('[name="bandit_market"]');
        if (banditMarketSel) {
            this._ensureMarketList().then(() => {
                const curMkt = banditMarketSel.dataset.current || '';
                banditMarketSel.innerHTML = '<option value="">None</option>' +
                    (this._marketList || []).map(m =>
                        `<option value="${_esc(m.name)}"${m.name===curMkt?' selected':''}>${_esc(m.name)}</option>`
                    ).join('');
            });
        }

        // Populate the portal "Link to" datalist with other known portal
        // tiles (autocomplete suggestions only — the field's current VALUE
        // was already set correctly, synchronously, in _buildEditForm).
        const portalInput  = root.querySelector('[name="portal_link_to"]');
        const portalStatus = root.querySelector('.hex-portal-status');
        if (portalInput) {
            if (portalStatus) {
                portalStatus.textContent = portalInput.value
                    ? `Currently linked to (${portalInput.value}).`
                    : 'Not currently a portal — enter another tile\'s coordinates to link it.';
            }
            this._ensurePortalList().then(() => {
                const dl = root.querySelector(`#portal-datalist-${q}-${r}`);
                if (!dl) return;
                const selfKey = `${q},${r}`;
                dl.innerHTML = (this._portalList || [])
                    .filter(p => `${p.q},${p.r}` !== selfKey)
                    .map(p => {
                        const status = p.partner ? `linked to ${p.partner.q},${p.partner.r}` : 'unlinked';
                        const owner  = p.owner ? ` — ${p.owner}` : '';
                        return `<option value="${p.q},${p.r}">${p.q},${p.r}${owner} (${status})</option>`;
                    }).join('');
            });
        }

        const btn = root.querySelector('.hex-save-btn');
        if (!btn) return;
        btn.addEventListener('click', async () => { try {
            const val = name => root.querySelector(`[name="${name}"]`)?.value?.trim() || null;

            const rKey = val('node_resource');
            const node = rKey ? { resource_type: rKey, type: 'resource' } : null;

            // Resolve city from select → denormalized {id, name, type}
            const cityId    = val('city_id');
            const nationBld = this._nationBuildings[val('owner') || ''] || { cities: [], districts: [] };
            const cityObj   = nationBld.cities.find(c => c.id === cityId);
            const city      = (cityId && cityId !== '__new__') ? (cityObj || { id: cityId }) : null;

            // Resolve district
            const distId  = val('district_id');
            const distObj = nationBld.districts.find(d => d.id === distId);
            const district = distId ? (distObj || { id: distId }) : null;

            // Resolve wonder
            const wonderId  = val('wonder_id');
            const wonderObj = (this._wonderList || []).find(w => w.id === wonderId);
            const wonder    = wonderId ? (wonderObj || { id: wonderId }) : null;

            // Resolve bandit camp
            const banditName   = val('bandit_name');
            const banditTier   = val('bandit_tier');
            const banditMarket = val('bandit_market');
            const bandit_camp  = (banditName && banditTier) ? { name: banditName, tier: parseInt(banditTier), market: banditMarket || '' } : null;

            const capital        = root.querySelector('[name="capital"]')?.checked || false;
            const portalLinkRaw  = val('portal_link_to');
            if (portalLinkRaw && !/^(-?\d+)\s*,\s*(-?\d+)$/.test(portalLinkRaw)) {
                this._showPaintError(`Portal "Link to" must be coordinates like "83,11" (got "${portalLinkRaw}").`);
                return;
            }
            if (portalLinkRaw) {
                const [, linkQStr, linkRStr] = portalLinkRaw.match(/^(-?\d+)\s*,\s*(-?\d+)$/);
                if (parseInt(linkQStr, 10) === q && parseInt(linkRStr, 10) === r) {
                    this._showPaintError('A portal cannot be linked to itself.');
                    return;
                }
            }
            const routeOwner   = val('route_owner');
            const routeTierStr = val('route_tier');
            const route        = (routeOwner && routeTierStr) ? { owner: routeOwner, tier: parseInt(routeTierStr) } : null;

            // Validate route terrain restrictions before hitting the server
            if (route) {
                const terrain = val('terrain') || 'disconnected';
                const blocked12 = new Set(['hazardous_land','hazardous_water','mountain','deep_water']);
                const blocked3  = new Set(['deep_water']);
                const blocked   = route.tier === 3 ? blocked3 : blocked12;
                if (blocked.has(terrain)) {
                    this._showPaintError(`Tier ${route.tier} routes cannot be built on ${TERRAIN_NAMES[terrain] || terrain} terrain.`);
                    return;
                }
            }

            const update = {
                terrain:  val('terrain') || 'disconnected',
                owner:    val('owner'),
                node,
                capital,
                route,
            };
            // Only include building fields if they differ from the original tile,
            // so that saving a tile (e.g. to change the node) doesn't wipe
            // existing buildings whose async-loaded selects weren't touched.
            const _origTile = this.tiles.get(`${q},${r}`) || {};
            const _origCity    = _origTile.city?.id    || null;
            const _origDist    = _origTile.district?.id || null;
            const _origWonder  = _origTile.wonder?.id  || null;
            const _origBandit  = _origTile.bandit_camp?.name || null;
            const _newCityId   = city?.id   || null;
            const _newDistId   = district?.id || null;
            const _newWonderId = wonder?.id || null;
            const _newBanditN  = bandit_camp?.name || null;
            if (_newCityId   !== _origCity)   update.city = city;
            if (_newDistId   !== _origDist)   update.district = district;
            if (_newWonderId !== _origWonder) update.wonder = wonder;
            if (_newBanditN  !== _origBandit) update.bandit_camp = bandit_camp;

            // Only include portal if the link actually changed — resolving a
            // link touches a SECOND tile as a side effect (see
            // routes/hex_map_routes.py's _resolve_portal_link), which the
            // offline pending-edit/batch mode has no mechanism to record for
            // that other tile. Re-submitting an unchanged value (e.g. just
            // editing terrain on an already-portal tile) must not re-trigger
            // that side effect at all.
            const _origPortalPairId = _origTile.portal?.pair_id || null;
            let _origPortalPartner = null;
            if (_origPortalPairId) {
                for (const [k, t] of this.tiles) {
                    if (k === `${q},${r}`) continue;
                    if (t?.portal?.pair_id === _origPortalPairId) { _origPortalPartner = k; break; }
                }
            }
            if (portalLinkRaw !== _origPortalPartner) {
                if (this._editMode) {
                    this._showPaintError('Portal links can\'t be changed while in batch-edit mode — switch to direct edit mode for this tile.');
                    return;
                }
                update.portal = portalLinkRaw ? { link_to: (() => {
                    const [, lq, lr] = portalLinkRaw.match(/^(-?\d+)\s*,\s*(-?\d+)$/);
                    return { q: parseInt(lq, 10), r: parseInt(lr, 10) };
                })() } : null;
            }

            const key = `${q},${r}`;

            if (this._editMode) {
                const rawOld  = this.tiles.get(key);
                const newTile = { ...(rawOld || { q, r }), ...update };
                this.tiles.set(key, newTile);
                this._recordPendingEdit(key, rawOld, newTile);
                this._computeNationLabels(); this._computeRegionLabels();
                if ('city' in update || 'district' in update || 'wonder' in update || 'owner' in update || 'capital' in update || 'portal' in update)
                    this._scheduleAdminRangeUpdate(rawOld?.owner ?? null, update.owner ?? null);
                this._showDetails(q, r);
                this.render();
            } else {
                const resp = await fetch(`/api/hex-map/tile/${q}/${r}`, {
                    method:  'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body:    JSON.stringify(update),
                });
                if (resp.ok) {
                    const old = this.tiles.get(key);
                    // Refresh nation color cache if owner changed
                    if (update.owner && update.owner !== (old && old.owner)) {
                        try {
                            const nc = await (await fetch('/api/hex-map/nation-list')).json();
                            if (nc.nations) {
                                this._nationList = nc.nations;
                                for (const n of nc.nations) {
                                    this.nationColors[n.name] = n.color;
                                    if (n.overlord) this._nationOverlords[n.name] = n.overlord;
                                    this.nationAdmin.set(n.name, n.admin || 1);
                                    this.nationNomadic.set(n.name, !!n.nomadic);
                                }
                            }
                        } catch (_) {}
                    }
                    this.tiles.set(key, { ...(old || { q, r }), ...update });
                    this._computeNationLabels(); this._computeRegionLabels();
                    if ('city' in update || 'district' in update || 'wonder' in update || 'owner' in update || 'capital' in update || 'portal' in update)
                        this._scheduleAdminRangeUpdate(old?.owner ?? null, update.owner ?? null);
                    this._showDetails(q, r);
                    this.render();
                } else {
                    const data = await resp.json().catch(() => ({}));
                    this._showPaintError(data.error || `Save failed (HTTP ${resp.status}).`);
                }
            }
        } catch (err) {
            this._showPaintError(`Save failed: ${err.message}`);
        } });
    }

    // -----------------------------------------------------------------------
    // Edit mode (change proposal system)
    // -----------------------------------------------------------------------

    get pendingEditCount() { return this._pendingEdits.size; }

    _recordPendingEdit(key, originalTile, newTile) {
        if (!this._pendingEdits.has(key)) {
            this._pendingEdits.set(key, { before: originalTile });
        }
        this._pendingEdits.get(key).after = newTile;
        this.canvas.dispatchEvent(new CustomEvent('hexmap:editchange', { bubbles: true }));
    }

    enterEditMode() {
        if (this._editMode) return;
        this._editMode     = true;
        this._pendingEdits = new Map();
        this._undoStack    = [];
        this.canvas.dispatchEvent(new CustomEvent('hexmap:editmodechange', { bubbles: true, detail: { active: true } }));
    }

    cancelEditMode() {
        if (!this._editMode) return;
        for (const [key, edit] of this._pendingEdits) {
            if (edit.before === undefined) {
                this.tiles.delete(key);
            } else {
                this.tiles.set(key, edit.before);
            }
        }
        this._pendingEdits = new Map();
        this._editMode     = false;
        this._undoStack    = [];
        this._buildTerrainPaths();
        this._computeNationLabels();
        this._computeRegionLabels();
        this._computeAllAdminRanges();
        this.render();
        this.canvas.dispatchEvent(new CustomEvent('hexmap:editmodechange', { bubbles: true, detail: { active: false } }));
    }

    _zoomToAxialBounds(minQ, maxQ, minR, maxR, targetW, targetH, padHexes = 1.5) {
        const w   = targetW  !== undefined ? targetW  : this.canvas.width;
        const h   = targetH  !== undefined ? targetH  : this.canvas.height;
        const pad = this.hexSize * padHexes;
        const corners = [
            this._axialToPixel(minQ, minR),
            this._axialToPixel(maxQ, minR),
            this._axialToPixel(minQ, maxR),
            this._axialToPixel(maxQ, maxR),
        ];
        const wxMin = Math.min(...corners.map(c => c.x)) - pad;
        const wxMax = Math.max(...corners.map(c => c.x)) + pad;
        const wyMin = Math.min(...corners.map(c => c.y)) - pad;
        const wyMax = Math.max(...corners.map(c => c.y)) + pad;
        const ww = wxMax - wxMin, wh = wyMax - wyMin;
        const zoom = Math.max(this.minZoom, Math.min(
            this.maxZoom,
            w * 0.94 / (ww || 1),
            h * 0.94 / (wh || 1),
        ));
        this.zoom = zoom;
        this.panX = w / 2 - ((wxMin + wxMax) / 2) * zoom;
        this.panY = h / 2 - ((wyMin + wyMax) / 2) * zoom;
    }

    // Wait for two animation frames so pending canvas renders have settled.
    _waitTwoFrames() {
        return new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    }

    // Create a temporary OSD viewer for screenshot capture.
    // Tiles are fetched through a Flask same-origin proxy (/api/hex-map/s3-proxy/tile)
    // so the OSD canvas stays same-origin and is never tainted — no crossOriginPolicy
    // needed, and the main map viewer is completely unaffected.
    // Returns the viewer once all tiles for the capture viewport are fully loaded,
    // or after a 6-second timeout so captures still proceed on slow connections.
    async _createCaptureViewer(captureW, captureH) {
        if (!this.bgDziUrl) return null;

        // Fetch the DZI manifest through the proxy to read image dimensions.
        let tileSource;
        try {
            const resp = await fetch(
                `/api/hex-map/s3-proxy/manifest?url=${encodeURIComponent(this.bgDziUrl)}`
            );
            if (!resp.ok) return null;
            const xmlText = await resp.text();
            const doc     = new DOMParser().parseFromString(xmlText, 'application/xml');
            const imgEl   = doc.querySelector('Image');
            const sizeEl  = doc.querySelector('Size');
            const imgW    = parseInt(sizeEl?.getAttribute('Width')   || '0');
            const imgH    = parseInt(sizeEl?.getAttribute('Height')  || '0');
            const tSize   = parseInt(imgEl?.getAttribute('TileSize') || '256');
            const ovlap   = parseInt(imgEl?.getAttribute('Overlap')  || '1');
            const fmt     = imgEl?.getAttribute('Format') || 'jpg';
            if (!imgW || !imgH) return null;

            const dziBase  = this.bgDziUrl.replace(/\.dzi$/, '');
            const maxLevel = Math.ceil(Math.log2(Math.max(imgW, imgH)));

            // Build a generic TileSource; route every tile through the Flask proxy.
            tileSource = new OpenSeadragon.TileSource({
                width: imgW, height: imgH,
                tileSize: tSize, tileOverlap: ovlap,
                minLevel: 0, maxLevel,
            });
            tileSource.getTileUrl = (level, x, y) => {
                const s3Url = `${dziBase}_files/${level}/${x}_${y}.${fmt}`;
                return `/api/hex-map/s3-proxy/tile?url=${encodeURIComponent(s3Url)}`;
            };
        } catch (_) {
            return null;
        }

        const container = document.createElement('div');
        container.style.cssText =
            `position:fixed;top:-${captureH + 20}px;left:0;` +
            `width:${captureW}px;height:${captureH}px;` +
            `visibility:hidden;pointer-events:none;`;
        document.body.appendChild(container);

        const viewer = OpenSeadragon({
            element:               container,
            prefixUrl:             'https://cdn.jsdelivr.net/npm/openseadragon@3.1.0/build/openseadragon/images/',
            showNavigationControl: false,
            mouseNavEnabled:       false,
            animationTime:         0,
            blendTime:             0,
            immediateRender:       true,
            // No crossOriginPolicy — tiles come from our own server (same origin).
        });
        viewer._container = container;

        return new Promise((resolve) => {
            const timeoutId = setTimeout(() => resolve(viewer), 6000);

            viewer.addOnceHandler('open-failed', () => {
                clearTimeout(timeoutId);
                resolve(null);
            });

            viewer.addOnceHandler('open', () => {
                // Sync viewport to match the capture canvas pan/zoom state.
                try {
                    const ww = this._worldWidth() * (this.bgScale || 1.0);
                    const l  = (-this.panX / this.zoom - (this.bgOffsetX || 0)) / ww;
                    const t  = (-this.panY / this.zoom - (this.bgOffsetY || 0)) / ww;
                    const w  = captureW / this.zoom / ww;
                    const h  = captureH / this.zoom / ww;
                    viewer.viewport.fitBounds(new OpenSeadragon.Rect(l, t, w, h), true);
                } catch (_) {}

                // Resolve once all tiles for this viewport are fully loaded.
                const onFullyLoaded = (event) => {
                    if (event.fullyLoaded) {
                        viewer.world.removeHandler('fully-loaded-change', onFullyLoaded);
                        clearTimeout(timeoutId);
                        resolve(viewer);
                    }
                };
                viewer.world.addHandler('fully-loaded-change', onFullyLoaded);
                if (viewer.world.getFullyLoaded()) {
                    viewer.world.removeHandler('fully-loaded-change', onFullyLoaded);
                    clearTimeout(timeoutId);
                    resolve(viewer);
                }
            });

            viewer.open(tileSource);
        });
    }

    // Composite an OSD capture-viewer canvas with the current hex offscreen canvas.
    _compositeCapture(captureViewer) {
        const bgCanvas = captureViewer?.drawer?.canvas;
        const W = this.canvas.width, H = this.canvas.height;
        const off  = document.createElement('canvas');
        off.width  = W;
        off.height = H;
        const octx = off.getContext('2d');
        if (bgCanvas) {
            try { octx.drawImage(bgCanvas, 0, 0, W, H); } catch (_) {}
        }
        octx.drawImage(this.canvas, 0, 0);
        return off.toDataURL('image/jpeg', 0.88);
    }

    async _generateChangeImages() {
        const keys = [...this._pendingEdits.keys()];
        if (!keys.length) return { before: null, after: null };

        let minQ = Infinity, maxQ = -Infinity, minR = Infinity, maxR = -Infinity;
        for (const key of keys) {
            const [q, r] = key.split(',').map(Number);
            if (q < minQ) minQ = q; if (q > maxQ) maxQ = q;
            if (r < minR) minR = r; if (r > maxR) maxR = r;
        }

        const CAPTURE_W = 500, CAPTURE_H = 375;
        const offCanvas = document.createElement('canvas');
        offCanvas.width  = CAPTURE_W;
        offCanvas.height = CAPTURE_H;

        const mainCanvas = this.canvas;
        const mainCtx    = this.ctx;
        const savedPanX  = this.panX, savedPanY = this.panY, savedZoom = this.zoom;

        this.canvas = offCanvas;
        this.ctx    = offCanvas.getContext('2d');
        this._capturingImage = true;

        this._zoomToAxialBounds(minQ, maxQ, minR, maxR, CAPTURE_W, CAPTURE_H);

        // Spin up the anonymous capture viewer ONCE — reused for both before and after.
        const captureViewer = await this._createCaptureViewer(CAPTURE_W, CAPTURE_H);

        // After state
        this._buildTerrainPaths();
        this.render();
        await this._waitTwoFrames();
        const afterImage = this._compositeCapture(captureViewer);

        // Before state
        for (const [key, edit] of this._pendingEdits) {
            if (edit.before === undefined) this.tiles.delete(key);
            else this.tiles.set(key, edit.before);
        }
        this._buildTerrainPaths();
        this.render();
        await this._waitTwoFrames();
        const beforeImage = this._compositeCapture(captureViewer);

        // Destroy the capture viewer and its container.
        if (captureViewer) {
            try { captureViewer.destroy(); } catch (_) {}
            try { captureViewer._container?.remove(); } catch (_) {}
        }

        // Restore after state, main canvas, and viewport.
        for (const [key, edit] of this._pendingEdits) {
            if (edit.after !== undefined) this.tiles.set(key, edit.after);
        }
        this._capturingImage = false;
        this.canvas = mainCanvas;
        this.ctx    = mainCtx;
        this.panX = savedPanX; this.panY = savedPanY; this.zoom = savedZoom;
        this._buildTerrainPaths();
        this.render();

        return { before: beforeImage, after: afterImage };
    }

    // Render the entire map to a high-resolution image and trigger a download.
    // Fixed layer set: political + nodes + luxury nodes + buildings, rendered from
    // the public (no-nation player) perspective so districts stay hidden.
    async downloadMapImage(targetWidth = 6000) {
        const dataUrl = await this.renderMapImageDataUrl(targetWidth);
        if (!dataUrl) return false;
        const link = document.createElement('a');
        link.href = dataUrl;
        link.download = `poa-map-${new Date().toISOString().slice(0, 10)}.jpg`;
        link.click();
        return true;
    }

    // Does the actual rendering for downloadMapImage, returning the
    // composited image as a data URL instead of triggering a browser
    // download -- shared with map.html's "?export_map=1" mode, which an
    // external screenshot service navigates to (then screenshots the
    // resulting <img id="map-export-image">) to post this same image to
    // Discord automatically after every tick, since nothing server-side
    // can otherwise reproduce this client-side canvas composite.
    async renderMapImageDataUrl(targetWidth = 6000) {
        if (!this.tiles.size) return null;

        // Tight world-space bounds from every tile's actual pixel position.
        // (Corner-combination q/r bounds badly overestimate the extent in axial
        // coordinates, producing huge empty margins.)
        const pad = this.hexSize * 1.5;
        let wxMin = Infinity, wxMax = -Infinity, wyMin = Infinity, wyMax = -Infinity;
        for (const key of this.tiles.keys()) {
            const [q, r] = key.split(',').map(Number);
            const p = this._axialToPixel(q, r);
            if (p.x < wxMin) wxMin = p.x; if (p.x > wxMax) wxMax = p.x;
            if (p.y < wyMin) wyMin = p.y; if (p.y > wyMax) wyMax = p.y;
        }
        wxMin -= pad; wxMax += pad; wyMin -= pad; wyMax += pad;
        const ww = wxMax - wxMin, wh = wyMax - wyMin;
        const aspect = wh / (ww || 1);

        // Capped so the OSD background viewer's canvas (container size × devicePixelRatio)
        // stays under the 16384px browser canvas limit on high-DPI displays.
        const MAX_DIM = 7000;
        let captureW = Math.min(targetWidth, MAX_DIM);
        let captureH = Math.round(captureW * aspect);
        if (captureH > MAX_DIM) { captureH = MAX_DIM; captureW = Math.round(captureH / aspect); }

        const offCanvas  = document.createElement('canvas');
        offCanvas.width  = captureW;
        offCanvas.height = captureH;

        // Save state
        const mainCanvas = this.canvas, mainCtx = this.ctx;
        const savedPanX = this.panX, savedPanY = this.panY, savedZoom = this.zoom;
        const savedLayers = { ...this.layers };

        // Fixed layer set for the export
        for (const k of Object.keys(this.layers)) this.layers[k] = false;
        this.layers.political    = true;
        this.layers.roads        = true;
        this.layers.nodes        = true;
        this.layers.luxury_nodes = true;
        this.layers.buildings    = true;

        this.canvas = offCanvas;
        this.ctx    = offCanvas.getContext('2d');
        this._capturingImage    = true;
        this._capturePublicView = true;

        let dataUrl = null;
        try {
            // Fit the tight world bounds exactly (bypasses interactive zoom clamps)
            this.zoom = Math.min(captureW / ww, captureH / wh);
            this.panX = captureW / 2 - ((wxMin + wxMax) / 2) * this.zoom;
            this.panY = captureH / 2 - ((wyMin + wyMax) / 2) * this.zoom;
            const capZoom = this.zoom, capPanX = this.panX, capPanY = this.panY;

            // Ensure city/wonder/district/capital icons are loaded (retries failures)
            await this._ensureIconImages();

            this._buildTerrainPaths();
            this.render();
            await this._waitTwoFrames();

            // Composite background + hex layers onto an opaque canvas (JPEG has no alpha).
            // The background is assembled tile-by-tile from the DZI pyramid rather than
            // through an OSD viewer, so every tile is guaranteed to be drawn.
            const out  = document.createElement('canvas');
            out.width  = captureW;
            out.height = captureH;
            const octx = out.getContext('2d');
            octx.fillStyle = '#1a1a2a';
            octx.fillRect(0, 0, captureW, captureH);
            try { await this._drawDziBackground(octx, capZoom, capPanX, capPanY); } catch (_) {}
            octx.drawImage(offCanvas, 0, 0);
            dataUrl = out.toDataURL('image/jpeg', 0.92);
        } finally {
            // Restore state
            this._capturingImage    = false;
            this._capturePublicView = false;
            this.layers  = savedLayers;
            this.canvas  = mainCanvas;
            this.ctx     = mainCtx;
            this.panX = savedPanX; this.panY = savedPanY; this.zoom = savedZoom;
            this._buildTerrainPaths();
            this.render();
        }

        return dataUrl;
    }

    // Render just the terrain fill layer — no satellite/DZI background, no political
    // colors, nodes, buildings, regions, or roads — and trigger a PNG download.
    async downloadTerrainImage(targetWidth = 6000) {
        if (!this.tiles.size) return false;

        const pad = this.hexSize * 1.5;
        let wxMin = Infinity, wxMax = -Infinity, wyMin = Infinity, wyMax = -Infinity;
        for (const key of this.tiles.keys()) {
            const [q, r] = key.split(',').map(Number);
            const p = this._axialToPixel(q, r);
            if (p.x < wxMin) wxMin = p.x; if (p.x > wxMax) wxMax = p.x;
            if (p.y < wyMin) wyMin = p.y; if (p.y > wyMax) wyMax = p.y;
        }
        wxMin -= pad; wxMax += pad; wyMin -= pad; wyMax += pad;
        const ww = wxMax - wxMin, wh = wyMax - wyMin;
        const aspect = wh / (ww || 1);

        const MAX_DIM = 7000;
        let captureW = Math.min(targetWidth, MAX_DIM);
        let captureH = Math.round(captureW * aspect);
        if (captureH > MAX_DIM) { captureH = MAX_DIM; captureW = Math.round(captureH / aspect); }

        const offCanvas  = document.createElement('canvas');
        offCanvas.width  = captureW;
        offCanvas.height = captureH;

        // Save state
        const mainCanvas  = this.canvas, mainCtx = this.ctx;
        const savedPanX   = this.panX, savedPanY = this.panY, savedZoom = this.zoom;
        const savedLayers = { ...this.layers };
        const savedBgImage = this.bgImage;

        // Terrain-only layer set, and no background image of any kind.
        for (const k of Object.keys(this.layers)) this.layers[k] = false;
        this.layers.terrain = true;
        this.bgImage = null;

        this.canvas = offCanvas;
        this.ctx    = offCanvas.getContext('2d');
        this._capturingImage    = true;
        this._capturePublicView = true;

        let dataUrl = null;
        try {
            this.zoom = Math.min(captureW / ww, captureH / wh);
            this.panX = captureW / 2 - ((wxMin + wxMax) / 2) * this.zoom;
            this.panY = captureH / 2 - ((wyMin + wyMax) / 2) * this.zoom;

            this._buildTerrainPaths();
            this.render();
            await this._waitTwoFrames();

            dataUrl = offCanvas.toDataURL('image/png');
        } finally {
            // Restore state
            this._capturingImage    = false;
            this._capturePublicView = false;
            this.layers  = savedLayers;
            this.bgImage = savedBgImage;
            this.canvas  = mainCanvas;
            this.ctx     = mainCtx;
            this.panX = savedPanX; this.panY = savedPanY; this.zoom = savedZoom;
            this._buildTerrainPaths();
            this.render();
        }

        if (!dataUrl) return false;
        const link = document.createElement('a');
        link.href = dataUrl;
        link.download = `poa-terrain-${new Date().toISOString().slice(0, 10)}.png`;
        link.click();
        return true;
    }

    // Assemble the DZI background directly onto a canvas by fetching every tile of
    // the appropriate pyramid level through the same-origin proxy. Deterministic —
    // unlike an OSD viewer, which can silently skip tiles under load. Tiles are
    // fetched with limited concurrency and up to 3 attempts each.
    async _drawDziBackground(octx, zoom, panX, panY) {
        if (!this.bgDziUrl) return false;

        const resp = await fetch(
            `/api/hex-map/s3-proxy/manifest?url=${encodeURIComponent(this.bgDziUrl)}`
        );
        if (!resp.ok) return false;
        const xmlText = await resp.text();
        const doc     = new DOMParser().parseFromString(xmlText, 'application/xml');
        const imgEl   = doc.querySelector('Image');
        const sizeEl  = doc.querySelector('Size');
        const imgW    = parseInt(sizeEl?.getAttribute('Width')   || '0');
        const imgH    = parseInt(sizeEl?.getAttribute('Height')  || '0');
        const tSize   = parseInt(imgEl?.getAttribute('TileSize') || '256');
        const ovlap   = parseInt(imgEl?.getAttribute('Overlap')  || '1');
        const fmt     = imgEl?.getAttribute('Format') || 'jpg';
        if (!imgW || !imgH) return false;

        const dziBase  = this.bgDziUrl.replace(/\.dzi$/, '');
        const maxLevel = Math.ceil(Math.log2(Math.max(imgW, imgH)));

        // Destination rect in capture-canvas pixels — same world placement the live
        // viewer uses: offset (bgOffsetX, bgOffsetY), width worldWidth × bgScale.
        const bgWorldW = this._worldWidth() * (this.bgScale || 1.0);
        const dx = (this.bgOffsetX || 0) * zoom + panX;
        const dy = (this.bgOffsetY || 0) * zoom + panY;
        const dw = bgWorldW * zoom;

        // Smallest pyramid level that still covers the destination resolution
        let level = maxLevel;
        for (let L = 0; L <= maxLevel; L++) {
            if (Math.ceil(imgW / Math.pow(2, maxLevel - L)) >= dw) { level = L; break; }
        }
        const scaleDiv = Math.pow(2, maxLevel - level);
        const lvlW  = Math.ceil(imgW / scaleDiv);
        const lvlH  = Math.ceil(imgH / scaleDiv);
        const scale = dw / lvlW;

        const jobs = [];
        for (let ty = 0; ty < Math.ceil(lvlH / tSize); ty++)
            for (let tx = 0; tx < Math.ceil(lvlW / tSize); tx++)
                jobs.push([tx, ty]);

        let jobIdx = 0;
        const worker = async () => {
            while (jobIdx < jobs.length) {
                const [tx, ty] = jobs[jobIdx++];
                const s3Url = `${dziBase}_files/${level}/${tx}_${ty}.${fmt}`;
                const url   = `/api/hex-map/s3-proxy/tile?url=${encodeURIComponent(s3Url)}`;
                for (let attempt = 0; attempt < 3; attempt++) {
                    try {
                        const r = await fetch(url);
                        if (!r.ok) { if (r.status === 404) break; continue; }
                        const bmp = await createImageBitmap(await r.blob());
                        // Interior tiles carry `ovlap` extra pixels on their leading edges
                        const px = tx * tSize - (tx > 0 ? ovlap : 0);
                        const py = ty * tSize - (ty > 0 ? ovlap : 0);
                        octx.drawImage(bmp,
                            dx + px * scale, dy + py * scale,
                            bmp.width * scale, bmp.height * scale);
                        if (bmp.close) bmp.close();
                        break;
                    } catch (_) { /* retry */ }
                }
            }
        };
        await Promise.all(Array.from({ length: 12 }, worker));
        return true;
    }

    async submitChange(reason) {
        if (!this._pendingEdits.size) return { ok: false, error: 'No edits to submit.' };

        let beforeImage = null, afterImage = null;
        try {
            const imgs = await this._generateChangeImages();
            beforeImage = imgs.before;
            afterImage  = imgs.after;
        } catch (_) {}

        const tiles = {};
        for (const [key, edit] of this._pendingEdits) {
            tiles[key] = { before: edit.before || null, after: edit.after || null };
        }

        try {
            const resp = await fetch('/api/hex-map/request-change', {
                method:  'POST',
                headers: { 'Content-Type': 'application/json' },
                body:    JSON.stringify({ tiles, reason: reason || null, before_image: beforeImage, after_image: afterImage }),
            });
            const data = await resp.json().catch(() => ({}));
            if (resp.ok) {
                this._pendingEdits = new Map();
                this._editMode     = false;
                this._undoStack    = [];
                this.canvas.dispatchEvent(new CustomEvent('hexmap:editmodechange', { bubbles: true, detail: { active: false } }));
                await this.loadTiles(null);
                return { ok: true, change_id: data.change_id };
            }
            return { ok: false, error: data.error || `HTTP ${resp.status}` };
        } catch (err) {
            return { ok: false, error: err.message };
        }
    }

    async saveDirect(reason) {
        if (!this._pendingEdits.size) return { ok: true };

        // Capture before/after images for the change log, same as submitChange.
        let beforeImage = null, afterImage = null;
        try {
            const imgs = await this._generateChangeImages();
            beforeImage = imgs.before;
            afterImage  = imgs.after;
        } catch (_) {}

        const tiles = {};
        for (const [key, edit] of this._pendingEdits) {
            tiles[key] = { before: edit.before || null, after: edit.after || null };
        }

        try {
            const resp = await fetch('/api/hex-map/save-map-edits', {
                method:  'POST',
                headers: { 'Content-Type': 'application/json' },
                body:    JSON.stringify({ tiles, reason: reason || null, before_image: beforeImage, after_image: afterImage }),
            });
            const data = await resp.json().catch(() => ({}));
            if (resp.ok) {
                this._pendingEdits = new Map();
                this._editMode     = false;
                this._undoStack    = [];
                this.canvas.dispatchEvent(new CustomEvent('hexmap:editmodechange', { bubbles: true, detail: { active: false } }));
                await this.loadTiles(null);
                return { ok: true, change_id: data.change_id };
            }
            return { ok: false, errors: data.errors || [`HTTP ${resp.status}`] };
        } catch (err) {
            return { ok: false, errors: [err.message] };
        }
    }

    // -----------------------------------------------------------------------
    // Viewport controls
    // -----------------------------------------------------------------------

    zoomIn()  { const vp = this._viewport(); this._zoomAround(vp.w / 2, vp.h / 2, 1.25); }
    zoomOut() { const vp = this._viewport(); this._zoomAround(vp.w / 2, vp.h / 2, 1 / 1.25); }
    resetView() { this._centerView(); this.render(); }

    _zoomAround(mx, my, factor) {
        const nz  = Math.max(this.minZoom, Math.min(this.maxZoom, this.zoom * factor));
        this.panX = mx - (mx - this.panX) * (nz / this.zoom);
        this.panY = my - (my - this.panY) * (nz / this.zoom);
        this.zoom = nz;
        this.render();
    }
}


// ---------------------------------------------------------------------------
// Small helpers used by detail panel HTML
// ---------------------------------------------------------------------------

function row(label, value) {
    return `<div class="hex-detail-row"><span class="hex-detail-label">${label}</span><span>${value}</span></div>`;
}

function _esc(str) {
    return String(str || '').replace(/&/g, '&amp;').replace(/"/g, '&quot;');
}
