#!/usr/bin/env bash
# keyframe-compat: re-encode the video of NEWLY ADDED films whose h264 keyframes are far apart (8-10 s
# in many x264 Blu-ray rips), so the Roku (Jellyfin Roku app) plays them without desync, lost audio or
# buffering. docs/keyframe-compat.md.
#
# Why: Jellyfin serves this Roku with HLS and COPIES the h264 video into 6 s pieces. Pieces can only be
# cut at keyframes, so with keyframes every 8-10 s the pieces do not match the playlist. The files
# themselves must have a keyframe every 2 s. Server settings cannot force a video re-encode here.
#
# Runs as the CronJob media/media-keyframe-compat (k8s/apps/media-keyframe-compat/), image
# jellyfin/jellyfin (jellyfin-ffmpeg). Bash + coreutils + awk + ffmpeg/ffprobe only. CPU only (no GPU).
#
# Modes (first argument, or MODE):
#   plan      read-only: one GAP line per file considered and one WOULD line per file it would encode.
#   apply     ONE FILE AT A TIME, smallest first: build <stem>.tmp-kf.<ext> in WORK_DIR (outside every
#             library root, same filesystem) (x264, keyframe every 2 s, all audio/subtitle/attachment
#             streams copied), verify it, then swap by RENAME: original -> <file>.orig-video, tmp -> <file>.
#             Never deletes a media file, never overwrites.
#   selftest  makes small synthetic clips under /tmp and runs plan/apply on them (no library access).
#
# Detection (no whole-file read): ffprobe video packet flags in 5 windows of WINDOW_SECONDS (120) at
# about 10, 30, 50, 70, 90 % of the duration; the largest distance between two keyframes is the file's
# max gap. NEEDS-KF when above KF_NEEDS_GAP (2.5 s). Regular files (~2.0 s) are skipped quietly.
#
# Knobs (env; ConfigMap media-keyframe-compat-control): ENABLED, MODE, NEWER_THAN, MAX_FILES, ONLY_FILE,
# MIN_FREE_GB, MIN_AGE_MINUTES, STOP_AFTER_HOURS, ENCODE_SPEED, THREADS, LIBRARY_ROOTS, STATE_DIR, WORK_DIR.
# EXCLUDE_DIRS comes from the optional hand-made ConfigMap media-keyframe-compat-exclude (NOT in git).
#
# Partial and failed outputs are NEVER in a library folder (Jellyfin scans those and listed a half-made
# copy as a second film): they live in WORK_DIR$<film folder>, which Jellyfin does not mount.
#
# Safety: never deletes; never overwrites (ffmpeg -n, mv --no-clobber + checks); swaps only after
# verification (duration +-2 s, same streams, keyframe gap <= 2.2 s in the same 5 windows); skips files
# modified in the last MIN_AGE_MINUTES, files not newer than NEWER_THAN, folders holding the temp/failed
# files of this tool OR of media-audio-compat, files that already have a .orig-video; needs free space
# >= 2x the file and >= MIN_FREE_GB; one file at a time, nice 15. Refuses to run while media-audio-compat
# holds its lock (they edit the same files). Flux postBuild substitution is disabled for this ConfigMap
# (kustomization.yaml): shell dollars are safe.
set -Eeuo pipefail
shopt -s nocasematch
umask 002

FFMPEG=${FFMPEG:-/usr/lib/jellyfin-ffmpeg/ffmpeg}
FFPROBE=${FFPROBE:-/usr/lib/jellyfin-ffmpeg/ffprobe}
LIBRARY_ROOTS=${LIBRARY_ROOTS:-/data/media/movies}
EXCLUDE_DIRS=${EXCLUDE_DIRS:-}          # newline-separated absolute folders, never touched
STATE_DIR=${STATE_DIR:-/data/keyframe-compat}
WORK_DIR=${WORK_DIR:-$STATE_DIR/work}  # temp and failed outputs; outside the library, same filesystem
OTHER_LOCK=${OTHER_LOCK:-/data/audio-compat/lock} # media-audio-compat's lock: never run at once
NEWER_THAN=${NEWER_THAN:-}              # absolute date-time; only files modified after it. "all" = no filter
MAX_FILES=${MAX_FILES:-0}               # 0 = no limit
ONLY_FILE=${ONLY_FILE:-}                # process just this path (ignores NEWER_THAN)
MIN_FREE_GB=${MIN_FREE_GB:-500}
MIN_AGE_MINUTES=${MIN_AGE_MINUTES:-15}
STOP_AFTER_HOURS=${STOP_AFTER_HOURS:-6} # a file is only started if it should finish within this; 0 = no limit
ENCODE_SPEED=${ENCODE_SPEED:-0.7}       # assumed encode speed (x real time) for that estimate; 2 cores
THREADS=${THREADS:-3}                   # x264 threads
KF_INTERVAL=${KF_INTERVAL:-2}           # seconds between forced keyframes
KF_NEEDS_GAP=${KF_NEEDS_GAP:-2.5}       # max gap above this = needs the fix
KF_VERIFY_GAP=${KF_VERIFY_GAP:-2.2}     # max gap allowed in the new file
DUR_TOL=${DUR_TOL:-2}                   # seconds of duration difference allowed
WINDOW_SECONDS=${WINDOW_SECONDS:-120}
X264_CRF=${X264_CRF:-18}
EXT_RE='\.(mkv|mp4|m4v)$'
OTHER_VIDEO_RE='\.(avi|mov|ts|wmv)$'

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
die() {
  log "FATAL: $*"
  log "FATAL: nothing was deleted or overwritten. See docs/keyframe-compat.md (Troubleshooting)."
  exit 1
}

# ------------------------------------------------------------------------------------------ probe
# probe FILE PREFIX: fills the global assoc array P with ffprobe's flat output, keys prefixed.
declare -A P
probe() {
  local file=$1 pre=$2 out line key val
  out=$("$FFPROBE" -v error -of flat=s=. \
    -show_entries "format=duration,format_name,size:stream=index,codec_type,codec_name,profile,channels,width,height,pix_fmt:stream_disposition:stream_tags=language,title,filename,mimetype:chapter=id" \
    -- "$file") || return 1
  while IFS= read -r line; do
    key=${line%%=*}
    val=${line#*=}
    val=${val#\"}
    val=${val%\"}
    P["$pre$key"]=$val
  done <<<"$out"
  local n=0
  while [[ -n ${P["${pre}streams.stream.$n.codec_type"]+x} ]]; do n=$((n + 1)); done
  P["${pre}n"]=$n
  n=0
  while [[ -n ${P["${pre}chapters.chapter.$n.id"]+x} ]]; do n=$((n + 1)); done
  P["${pre}nch"]=$n
}
sp() { printf '%s' "${P["$1streams.stream.$2.$3"]:-}"; } # sp PREFIX INDEX FIELD
clear_prefix() { local k; for k in "${!P[@]}"; do [[ $k == "$1".* ]] && unset 'P[$k]'; done; return 0; }

# main_video PREFIX: prints "<absolute index> <index among video streams>" of the first real (not cover
# art) video stream; nothing if there is none.
main_video() {
  local i v=0
  for ((i = 0; i < ${P[${1}n]}; i++)); do
    if [[ $(sp "$1" "$i" codec_type) == video ]]; then
      if [[ $(sp "$1" "$i" disposition.attached_pic) != 1 ]]; then echo "$i $v"; return 0; fi
      v=$((v + 1))
    fi
  done
  return 0
}
# disp PREFIX INDEX: every disposition flag that is set on the stream ("default+forced"), "-" if none.
DISPOSITIONS="default dub original comment lyrics karaoke forced hearing_impaired visual_impaired clean_effects
  attached_pic timed_thumbnails non_diegetic captions descriptions metadata dependent still_image multilayer"
disp() {
  local d out=""
  for d in $DISPOSITIONS; do
    if [[ $(sp "$1" "$2" "disposition.$d") == 1 ]]; then out+="${out:++}$d"; fi
  done
  printf '%s' "${out:--}"
}
# sig PREFIX TYPE: one line per stream of that type, to compare before/after.
sig() {
  local i out=""
  for ((i = 0; i < ${P[${1}n]}; i++)); do
    [[ $(sp "$1" "$i" codec_type) == "$2" ]] || continue
    case $2 in
      video) out+="$(sp "$1" "$i" codec_name):$(sp "$1" "$i" width)x$(sp "$1" "$i" height):$(disp "$1" "$i");" ;;
      audio) out+="$(sp "$1" "$i" codec_name):$(sp "$1" "$i" channels):$(sp "$1" "$i" tags.language):$(disp "$1" "$i");" ;;
      subtitle) out+="$(sp "$1" "$i" codec_name):$(sp "$1" "$i" tags.language):$(disp "$1" "$i");" ;;
      *) out+="$(sp "$1" "$i" codec_name);" ;;
    esac
  done
  printf '%s' "$out"
}

# Matroska cover art is an ATTACHMENT in the file that ffprobe shows as a video stream (attached_pic).
# ffmpeg -c copy would write it back as an ordinary video track, so it is extracted and re-attached.
is_mkv_cover() { [[ ${P["${1}format.format_name"]:-} == *matroska* && $(sp "$1" "$2" disposition.attached_pic) == 1 ]]; }
# cover_args FILE DIR PREFIX: extracts each cover into DIR; sets CMAP (drop it from -map) and CATT
# (attach it again, after the other attachments, with its file name, type and title). Fails loudly.
CMAP=() CATT=()
cover_args() {
  local f=$1 dir=$2 pre=$3 i nt=0 k val
  CMAP=() CATT=()
  for ((i = 0; i < ${P[${pre}n]}; i++)); do
    if [[ $(sp "$pre" "$i" codec_type) == attachment ]]; then nt=$((nt + 1)); fi
  done
  for ((i = 0; i < ${P[${pre}n]}; i++)); do
    is_mkv_cover "$pre" "$i" || continue
    "$FFMPEG" -nostdin -v error -n -i "$f" -map "0:$i" -c copy -frames:v 1 -f image2 -update 1 "$dir/$i" || return 1
    [[ -s $dir/$i ]] || return 1
    CMAP+=(-map "-0:$i")
    CATT+=(-attach "$dir/$i")
    for k in filename mimetype title; do
      val=$(sp "$pre" "$i" "tags.$k")
      if [[ -n $val ]]; then CATT+=("-metadata:s:t:$nt" "$k=$val"); fi
    done
    nt=$((nt + 1))
  done
}
# disposition_args PREFIX: sets DARGS to one -disposition option per video, audio and subtitle stream,
# giving it the default flag it has in the original (the other flags are copied by ffmpeg). Needed: with
# NO -disposition option, ffmpeg itself marks the first stream of a type as default when there are two or
# more and none is default. (The matroska muxer's -default_mode is already "passthrough"; not the cause.)
# Numbers are per type: -map keeps the order within a type (attachments go last, data is dropped, mkv
# cover art is re-attached and gets no option).
DARGS=()
disposition_args() {
  local i t v=0 a=0 s=0 n flag
  DARGS=()
  for ((i = 0; i < ${P[${1}n]}; i++)); do
    case $(sp "$1" "$i" codec_type) in
      video)
        if is_mkv_cover "$1" "$i"; then continue; fi
        t=v n=$v; v=$((v + 1)) ;;
      audio) t=a n=$a; a=$((a + 1)) ;;
      subtitle) t=s n=$s; s=$((s + 1)) ;;
      *) continue ;;
    esac
    if [[ $(sp "$1" "$i" disposition.default) == 1 ]]; then flag=+default; else flag=-default; fi
    DARGS+=("-disposition:$t:$n" "$flag")
  done
}

# classify FILE: sets CLASS (CANDIDATE|SKIP-*) REASON VABS VREL DUR VCODEC. Probes into prefix o.
CLASS="" REASON="" VABS="" VREL="" DUR="" VCODEC="" NVIDEO=0 CHTRACKS=0
classify() {
  local file=$1 i t c nreal=0 odd="" fmt want mv
  CLASS="" REASON="" VABS="" VREL="" DUR="" VCODEC="" NVIDEO=0 CHTRACKS=0
  clear_prefix o
  if ! probe "$file" o. 2>/dev/null; then CLASS=SKIP-PROBE-ERROR REASON="ffprobe failed"; return 0; fi
  fmt=${P[o.format.format_name]:-?}
  DUR=${P[o.format.duration]:-}
  if [[ $file =~ \.mkv$ ]]; then want=matroska; else want=mp4; fi
  if [[ $fmt != *$want* ]]; then CLASS=SKIP-CONTAINER REASON="extension says $want, container is $fmt"; return 0; fi
  for ((i = 0; i < ${P[o.n]}; i++)); do
    t=$(sp o. "$i" codec_type) c=$(sp o. "$i" codec_name)
    case $t in
      video)
        NVIDEO=$((NVIDEO + 1))
        if [[ $(sp o. "$i" disposition.attached_pic) != 1 ]]; then nreal=$((nreal + 1)); fi ;;
      audio | subtitle) ;;
      attachment) [[ $want == matroska ]] || odd+="${odd:+,}attachment" ;;
      data) # an mp4 chapter track shows up as bin_data; chapters are rebuilt by -map_chapters, so it is not copied
        if [[ $want == mp4 && $c == bin_data && ${P[o.nch]} -gt 0 ]]; then CHTRACKS=$((CHTRACKS + 1)); else odd+="${odd:+,}$t($c)"; fi ;;
      *) odd+="${odd:+,}$t($c)" ;;
    esac
  done
  mv=$(main_video o.)
  if [[ -z $mv || $nreal == 0 ]]; then CLASS=SKIP-NO-VIDEO REASON="no video stream"; return 0; fi
  VABS=${mv% *} VREL=${mv#* }
  VCODEC=$(sp o. "$VABS" codec_name)
  if [[ $VCODEC != h264 ]]; then CLASS=SKIP-NOT-H264 REASON="video codec is $VCODEC"; return 0; fi
  if ((nreal != 1)); then CLASS=SKIP-MULTI-VIDEO REASON="$nreal video streams"; return 0; fi
  if [[ -n $odd ]]; then CLASS=SKIP-ODD-STREAMS REASON="streams this tool will not copy: $odd"; return 0; fi
  if [[ -z $DUR || ${DUR%.*} -lt 1 ]]; then CLASS=SKIP-NO-DURATION REASON="no duration"; return 0; fi
  CLASS=CANDIDATE
}

# ------------------------------------------------------------------------------------------ gaps
# gap_of FILE ABS_STREAM START AVAIL: max distance (s) between video keyframes in one window.
# Fewer than 2 keyframes in the window = no better than the window itself (AVAIL).
gap_of() {
  "$FFPROBE" -v error -select_streams "$2" -read_intervals "$3%+$WINDOW_SECONDS" \
    -show_entries packet=pts_time,dts_time,flags -of csv=p=0 -- "$1" |
    awk -F, -v avail="$4" '
      $3 ~ /K/ { t = ($1 ~ /^-?[0-9.]+$/) ? $1 : $2; if (t ~ /^-?[0-9.]+$/) { k[n++] = t + 0 } }
      END {
        if (n < 2) { printf "%.3f\n", avail; exit }
        for (i = 1; i < n; i++) { v = k[i]; j = i - 1; while (j >= 0 && k[j] > v) { k[j + 1] = k[j]; j-- } k[j + 1] = v }
        m = 0
        for (i = 1; i < n; i++) { g = k[i] - k[i - 1]; if (g > m) m = g }
        printf "%.3f\n", m
      }'
}
# max_gap FILE ABS_STREAM DURATION: largest gap over the 5 windows (about 10/30/50/70/90 %).
max_gap() {
  local f=$1 s=$2 dur=$3 p start avail g best=0
  for p in 10 30 50 70 90; do
    read -r start avail < <(awk -v d="$dur" -v p="$p" -v w="$WINDOW_SECONDS" \
      'BEGIN { s = d * p / 100; m = d - w; if (m < 0) m = 0; if (s > m) s = m; a = d - s; if (a > w) a = w; printf "%.3f %.3f\n", s, a }')
    g=$(gap_of "$f" "$s" "$start" "$avail") || return 1
    [[ $g =~ ^[0-9.]+$ ]] || return 1
    best=$(awk -v a="$best" -v b="$g" 'BEGIN { printf "%.3f", (b > a ? b : a) }')
  done
  printf '%s\n' "$best"
}
gt() { awk -v a="$1" -v b="$2" 'BEGIN { exit !(a > b) }'; } # a > b

# ------------------------------------------------------------------------------------- file list
excluded() {
  local d
  while IFS= read -r d; do
    [[ -z $d ]] && continue
    d=${d%/}
    if [[ $1 == "$d" || $1 == "$d"/* ]]; then return 0; fi
  done <<<"$EXCLUDE_DIRS"
  return 1
}
# list_files: NUL-separated "size<TAB>path", smallest first. Skips folders named sample(s), extra(s), trailer(s).
list_files() {
  local root
  for root in $LIBRARY_ROOTS; do
    [[ -d $root ]] || die "library root $root not found"
    find "$root" \( -type d \( -iname sample -o -iname samples -o -iname extras -o -iname extra \
      -o -iname trailers -o -iname trailer \) -prune \) -o -type f -printf '%s\t%p\0'
  done | sort -z -n -s -k1,1
}

# ------------------------------------------------------------------------------------------- json
js() {
  local s=$1
  s=${s//\\/\\\\}; s=${s//\"/\\\"}; s=${s//$'\t'/\\t}; s=${s//$'\n'/\\n}; s=${s//$'\r'/\\r}
  printf '"%s"' "$s"
}
ledger() { # result file [key value]...
  local line
  [[ -d $STATE_DIR ]] || return 0 # plan mode never writes
  line="{\"time\":$(js "$(date -u +%FT%TZ)"),\"run\":$(js "$RUN"),\"result\":$(js "$1"),\"file\":$(js "$2")"
  shift 2
  while (($#)); do line+=",$(js "$1"):$(js "$2")"; shift 2; done
  printf '%s}\n' "$line" >>"$STATE_DIR/ledger.jsonl"
}

# --------------------------------------------------------------------------------------- one file
CURRENT_TMP="" CURRENT_FILE="" FF_PID="" ERRORS=0
keep_failed() { # tmp -> renames to <stem>.failed-kf (not a video extension); prints where it went
  local tmp=$1 kept
  kept=$(printf '%s' "$tmp" | sed -E 's/\.tmp-kf\.[A-Za-z0-9]+$/.failed-kf/')
  if [[ -e $kept ]]; then kept="$kept.$RUN"; fi
  mv -T --no-clobber --no-copy -- "$tmp" "$kept" || true
  if [[ -e $tmp ]]; then printf '(rename failed, still %s)' "$tmp"; else printf '%s' "$kept"; fi
}
# fail_file file tmp message: this file failed, keep the half-made output in WORK_DIR, outside the library.
# The run goes on with the next folder and ends non-zero.
fail_file() {
  local f=$1 tmp=$2 msg=$3 kept=""
  if [[ -e $tmp ]]; then kept=$(keep_failed "$tmp"); fi
  ledger failed "$f" error "$msg" kept "$kept"
  log "FAILED $f: $msg${kept:+ (unfinished output kept as $kept; original untouched; folder is skipped until you look)}"
  ERRORS=$((ERRORS + 1))
  CURRENT_TMP="" CURRENT_FILE=""
  RESULT=failed
}
on_term() {
  log "stop requested (SIGTERM)"
  if [[ -n $FF_PID ]]; then kill "$FF_PID" 2>/dev/null || true; wait "$FF_PID" 2>/dev/null || true; fi
  if [[ -n $CURRENT_TMP && -e $CURRENT_TMP ]]; then
    local kept
    kept=$(keep_failed "$CURRENT_TMP")
    ledger interrupted "$CURRENT_FILE" kept "$kept"
    log "STOPPED while encoding $CURRENT_FILE: half-made file kept as $kept, original untouched. Delete that file to let the folder be retried."
  fi
  exit 0 # a stop is clean
}

# verify FILE TMP DUR0: sets VERR (empty = good) and NEWGAP.
VERR="" NEWGAP=""
verify() {
  local f=$1 tmp=$2 d0=$3 mv nabs
  VERR="" NEWGAP=""
  clear_prefix n
  if ! probe "$tmp" n. 2>/dev/null; then VERR="ffprobe of the new file failed"; return 0; fi
  local t
  for t in video audio subtitle attachment; do
    if [[ $(sig o. $t) != "$(sig n. $t)" ]]; then
      VERR="$t streams differ: before [$(sig o. $t)] after [$(sig n. $t)]"
      return 0
    fi
  done
  if [[ ${P[o.nch]} != "${P[n.nch]}" ]]; then VERR="chapter count ${P[o.nch]} -> ${P[n.nch]}"; return 0; fi
  mv=$(main_video n.)
  nabs=${mv% *}
  if [[ -z $nabs ]]; then VERR="no video stream in the new file"; return 0; fi
  [[ $(sp n. "$nabs" codec_name) == h264 ]] || { VERR="new video is $(sp n. "$nabs" codec_name), not h264"; return 0; }
  [[ $(sp n. "$nabs" pix_fmt) == yuv420p ]] || { VERR="new pix_fmt is $(sp n. "$nabs" pix_fmt), not yuv420p"; return 0; }
  local d1=${P[n.format.duration]:-0}
  if ! awk -v a="$d0" -v b="$d1" -v t="$DUR_TOL" 'BEGIN { d = a - b; if (d < 0) d = -d; exit !(d <= t) }'; then
    VERR="duration $d1 s vs original $d0 s (allowed +-$DUR_TOL s)"
    return 0
  fi
  local nsize osize
  nsize=$(stat -c %s -- "$tmp") osize=${P[o.format.size]:-0}
  if ((nsize * 20 < osize)); then VERR="new file is only $nsize bytes (original $osize)"; return 0; fi
  if ! NEWGAP=$(max_gap "$tmp" "$nabs" "$d0"); then VERR="keyframe measurement of the new file failed"; return 0; fi
  if gt "$NEWGAP" "$KF_VERIFY_GAP"; then VERR="max keyframe gap of the new file is ${NEWGAP}s, allowed $KF_VERIFY_GAP s"; return 0; fi
  return 0
}

RESULT=""
process() { # file size oldgap; sets RESULT=ok|failed (called without ||, so set -e holds)
  local f=$1 size=$2 oldgap=$3 dir base stem ext tmp orig st0 st1 avail need t0 secs
  dir=$(dirname -- "$f") base=$(basename -- "$f") stem=${base%.*} ext=${base##*.}
  # The work folder mirrors the film's folder, so equal names in different folders cannot collide.
  tmp="$WORK_DIR$dir/$stem.tmp-kf.$ext" orig="$f.orig-video"
  st0=$(stat -c '%s %Y %i' -- "$f")
  avail=$(df -B1 --output=avail -- "$dir" | tail -1 | tr -d ' ')
  need=$((size * 2 > MIN_FREE_GB * 1000000000 ? size * 2 : MIN_FREE_GB * 1000000000))
  if ((avail < size * 2 || avail < MIN_FREE_GB * 1000000000)); then
    ledger stopped-low-space "$f" avail_bytes "$avail" need_bytes "$need"
    die "free space $((avail / 1000000000)) GB < needed $((need / 1000000000)) GB (2x file and >= $MIN_FREE_GB GB)"
  fi

  mkdir -p -- "$WORK_DIR$dir"
  # A rename cannot cross filesystems, and copying would grow a partial file inside the library.
  if [[ $(stat -c %d -- "$WORK_DIR$dir") != "$(stat -c %d -- "$dir")" ]]; then
    die "WORK_DIR $WORK_DIR is not on the same filesystem as $dir: refusing to copy across volumes"
  fi

  local a=(-nostdin -hide_banner -nostats -loglevel warning -n -i "$f")
  local v=$VREL vi cdir
  cdir=$(mktemp -d)
  if ! cover_args "$f" "$cdir" o.; then
    rm -rf -- "$cdir"
    fail_file "$f" "$tmp" "could not extract the cover art"
    return 0
  fi
  if [[ $ext == mkv ]]; then v=0; fi # covers are not mapped there, and there is one real video stream
  # Order: every stream except attachments (same order), then attachments (Matroska refuses an
  # attachment stream before other streams). Everything is copied except the one real video stream.
  a+=(-map 0 -map -0:t)
  if ((CHTRACKS > 0)); then a+=(-map -0:d); fi
  a+=("${CMAP[@]}" -map "0:t?" "${CATT[@]}" -c:a copy -c:s copy -c:t copy "-c:v:$v" libx264 "-preset:v:$v" veryfast "-crf:v:$v" "$X264_CRF"
    "-profile:v:$v" high "-pix_fmt:v:$v" yuv420p "-sc_threshold:v:$v" 0 "-threads:v:$v" "$THREADS"
    "-force_key_frames:v:$v" "expr:gte(t,n_forced*$KF_INTERVAL)" "-fps_mode:v:$v" passthrough
    -map_metadata 0 -map_chapters 0 -max_muxing_queue_size 4096)
  for ((vi = 0; vi < NVIDEO; vi++)); do # cover art streams (mp4) are copied
    if ((vi != v)) && [[ $ext != mkv ]]; then a+=("-c:v:$vi" copy); fi
  done
  local tag
  for tag in BPS NUMBER_OF_BYTES NUMBER_OF_FRAMES DURATION _STATISTICS_TAGS _STATISTICS_WRITING_APP _STATISTICS_WRITING_DATE_UTC; do
    a+=("-metadata:s:v:$v" "$tag=" "-metadata:s:v:$v" "$tag-eng=")
  done
  disposition_args o.
  a+=("${DARGS[@]}")
  if [[ $ext == mkv ]]; then a+=(-f matroska); else a+=(-movflags +faststart -f mp4); fi
  a+=("$tmp")

  log "BUILD $f ($((size / 1000000)) MB, max gap ${oldgap}s -> every ${KF_INTERVAL}s, ~$(awk -v d="$DUR" -v s="$ENCODE_SPEED" 'BEGIN { printf "%d", d / s / 60 }') min)"
  t0=$(date +%s)
  CURRENT_TMP=$tmp CURRENT_FILE=$f
  local rc=0
  nice -n 15 "$FFMPEG" "${a[@]}" &
  FF_PID=$!
  wait "$FF_PID" || rc=$?
  FF_PID=""
  rm -rf -- "$cdir" # our own mktemp folder under /tmp
  if ((rc != 0)); then fail_file "$f" "$tmp" "ffmpeg exit $rc while building"; return 0; fi

  verify "$f" "$tmp" "${P[o.format.duration]}"
  if [[ -n $VERR ]]; then fail_file "$f" "$tmp" "verify: $VERR"; return 0; fi

  # ---- swap by rename (never delete, never overwrite)
  st1=$(stat -c '%s %Y %i' -- "$f")
  if [[ $st0 != "$st1" ]]; then fail_file "$f" "$tmp" "original changed while building ($st0 -> $st1)"; return 0; fi
  if [[ -e $orig ]]; then fail_file "$f" "$tmp" "$orig appeared while building"; return 0; fi
  mv -T --no-clobber -- "$f" "$orig" || true
  if [[ -e $f || ! -e $orig ]]; then fail_file "$f" "$tmp" "rename of the original to .orig-video failed"; return 0; fi
  mv -T --no-clobber --no-copy -- "$tmp" "$f" || true
  if [[ -e $tmp || ! -e $f ]]; then
    mv -T --no-clobber -- "$orig" "$f" || true
    if [[ -e $f ]]; then
      fail_file "$f" "$tmp" "LOUD: rename of the new file into place failed; the original was renamed back"
    else
      fail_file "$f" "$tmp" "LOUD: rename of the new file into place failed AND renaming the original back failed: it is $orig"
    fi
    return 0
  fi
  CURRENT_TMP="" CURRENT_FILE=""
  # remove the now empty mirror folders (rmdir only removes empty ones)
  local d="$WORK_DIR$dir"
  while [[ $d == "$WORK_DIR"/* ]]; do
    rmdir -- "$d" 2>/dev/null || break
    d=${d%/*}
  done
  secs=$(($(date +%s) - t0))
  local nsize
  nsize=$(stat -c %s -- "$f")
  log "DONE  $f in ${secs}s: ${oldgap}s -> ${NEWGAP}s max gap, $((size / 1000000)) -> $((nsize / 1000000)) MB, backup $orig"
  ledger "done" "$f" orig_bytes "$size" new_bytes "$nsize" gap_before_s "$oldgap" gap_after_s "$NEWGAP" \
    duration_s "${P[o.format.duration]}" seconds "$secs" backup "$orig"
  RESULT=ok
}

# ------------------------------------------------------------------------------------------ modes
busy_in() { # film folder: prints one temp/failed file of either tool, in it or in its work folder
  local d
  for d in "$1" "$WORK_DIR$1"; do
    [[ -d $d ]] || continue
    find "$d" -maxdepth 1 -type f \( -name '*.tmp-kf.*' -o -name '*.failed-kf*' -o -name '*.tmp-ac3.mkv' -o -name '*.failed-ac3*' \) -print -quit | grep . && return 0
  done
  return 0
}
# check_work_dir: WORK_DIR must be an absolute path outside every library root (resolved, so that a
# symlink cannot lead back in). Fails loudly; there is no fallback to the film's folder.
check_work_dir() {
  local work root r
  [[ $WORK_DIR == /* ]] || die "WORK_DIR '$WORK_DIR' is not an absolute path"
  work=$(realpath -m -- "$WORK_DIR")
  for root in $LIBRARY_ROOTS; do
    r=$(realpath -m -- "$root")
    if [[ $work == "$r" || $work == "$r"/* || $r == "$work"/* ]]; then
      die "WORK_DIR $WORK_DIR overlaps the library root $root: Jellyfin would see unfinished files"
    fi
  done
}

run() {
  local mode=$1 size f ndone=0 skipped=0 seen=0 old=0 regular=0 need=0 deadline=0 cutoff=0 now mt added b age busy gap est
  RUN=$(date -u +%Y%m%dT%H%M%SZ)
  if [[ ${ENABLED:-true} != true ]]; then log "ENABLED=${ENABLED:-} : kill switch, nothing done"; return 0; fi
  [[ -x $FFMPEG && -x $FFPROBE ]] || die "ffmpeg/ffprobe not found at $FFMPEG / $FFPROBE"
  if [[ -z $NEWER_THAN ]]; then die "NEWER_THAN is empty. Set a date-time (e.g. 2026-12-08T17:00-08:00) or the word 'all' to consider the whole library."; fi
  if [[ ${NEWER_THAN,,} != all ]]; then
    cutoff=$(date -d "$NEWER_THAN" +%s 2>/dev/null) || die "NEWER_THAN='$NEWER_THAN' is not a date-time"
  fi
  if [[ $STOP_AFTER_HOURS != 0 ]]; then deadline=$(($(date +%s) + STOP_AFTER_HOURS * 3600)); fi
  check_work_dir
  if [[ $mode == apply ]]; then
    if [[ -e $OTHER_LOCK ]]; then
      die "media-audio-compat is running ($OTHER_LOCK exists: $(cat "$OTHER_LOCK/owner" 2>/dev/null)). The two tools edit the same files and never run at once. Try again later."
    fi
    mkdir -p -- "$STATE_DIR"
    if ! mkdir -- "$STATE_DIR/lock" 2>/dev/null; then
      die "another run holds $STATE_DIR/lock ($(cat "$STATE_DIR/lock/owner" 2>/dev/null)). If no job is running, remove that folder by hand."
    fi
    echo "run $RUN pod ${HOSTNAME:-?}" >"$STATE_DIR/lock/owner"
    trap 'rm -f -- "$STATE_DIR/lock/owner"; rmdir -- "$STATE_DIR/lock" 2>/dev/null || true' EXIT
    trap on_term TERM INT
  fi
  log "run $RUN mode=$mode roots='$LIBRARY_ROOTS' newer_than='$NEWER_THAN' max_files=$MAX_FILES only='${ONLY_FILE}' stop_after=${STOP_AFTER_HOURS}h min_free=${MIN_FREE_GB}GB"
  while IFS=$'\t' read -r -d '' size f; do
    if [[ $f =~ $OTHER_VIDEO_RE && -z $ONLY_FILE ]]; then continue; fi
    [[ $f =~ $EXT_RE ]] || continue
    [[ $f == *.tmp-kf.* || $f == *.tmp-ac3.mkv ]] && continue
    if [[ -n $ONLY_FILE && $f != "$ONLY_FILE" ]]; then continue; fi
    excluded "$f" && continue
    seen=$((seen + 1))
    mt=$(stat -c %Y -- "$f")
    # "Added" time = the oldest of the file and its backups: a rename keeps the backup's mtime, while
    # media-audio-compat's (or our own) swap gives the new file a fresh one.
    added=$mt
    for b in "$f.orig-audio" "$f.orig-video"; do
      if [[ -e $b ]] && (($(stat -c %Y -- "$b") < added)); then added=$(stat -c %Y -- "$b"); fi
    done
    if [[ -z $ONLY_FILE && $cutoff != 0 ]] && ((added <= cutoff)); then old=$((old + 1)); continue; fi
    now=$(date +%s)
    age=$((now - mt))
    if ((age < MIN_AGE_MINUTES * 60)); then
      log "SKIP-RECENT (modified ${age}s ago) $f"; skipped=$((skipped + 1)); ledger skipped-recent "$f"; continue
    fi
    busy=$(busy_in "$(dirname -- "$f")")
    if [[ -n $busy ]]; then
      log "SKIP-FOLDER-BUSY (temp/failed file of this tool or media-audio-compat: $busy) $f"
      skipped=$((skipped + 1)); ledger skipped-busy "$f" busy "$busy"; continue
    fi
    classify "$f"
    if [[ $CLASS != CANDIDATE ]]; then
      log "$CLASS ($REASON) $f"; skipped=$((skipped + 1))
      if [[ $CLASS == SKIP-PROBE-ERROR ]]; then ERRORS=$((ERRORS + 1)); fi
      continue
    fi
    if ! gap=$(max_gap "$f" "$VABS" "$DUR"); then
      log "FAILED keyframe measurement (ffprobe error) $f"; ERRORS=$((ERRORS + 1)); skipped=$((skipped + 1)); continue
    fi
    if ! gt "$gap" "$KF_NEEDS_GAP"; then
      log "GAP ${gap}s ok $f"; regular=$((regular + 1)); continue
    fi
    log "GAP ${gap}s NEEDS-KF (above ${KF_NEEDS_GAP}s) $f"
    need=$((need + 1))
    if [[ -e $f.orig-video ]]; then
      log "SKIP-ORIG-EXISTS (backup $f.orig-video exists; already done once?) $f"; skipped=$((skipped + 1)); ledger skipped-orig-exists "$f"; continue
    fi
    est=$(awk -v d="$DUR" -v s="$ENCODE_SPEED" 'BEGIN { printf "%d", d / s }')
    if [[ $mode == plan ]]; then
      printf 'WOULD %s MB, ~%s min\t%s\tmax gap %ss\n' "$((size / 1000000))" "$((est / 60))" "$f" "$gap"
      ndone=$((ndone + 1))
    else
      if ((deadline && now + est > deadline)); then
        log "SKIP-NO-TIME (needs ~$((est / 60)) min, $(( (deadline - now) / 60 )) min left in this run; a later night does it) $f"
        skipped=$((skipped + 1)); continue
      fi
      RESULT=""
      process "$f" "$size" "$gap"
      if [[ $RESULT == ok ]]; then ndone=$((ndone + 1)); else skipped=$((skipped + 1)); fi
    fi
    if ((MAX_FILES > 0 && ndone >= MAX_FILES)); then log "MAX_FILES=$MAX_FILES reached"; break; fi
  done < <(list_files)
  if [[ -n $ONLY_FILE && $seen == 0 ]]; then die "ONLY_FILE $ONLY_FILE not found in the library roots (or not mkv/mp4/m4v)"; fi
  log "run $RUN finished: $([[ $mode == plan ]] && echo would-process || echo converted)=$ndone needs-kf=$need regular=$regular skipped=$skipped older-than-cutoff=$old seen=$seen errors=$ERRORS"
  log "Jellyfin picks up the changed files at its next scheduled library scan (no API key here by design)."
  if ((ERRORS > 0)); then log "FATAL: $ERRORS problem(s) above: this Job ends FAILED on purpose."; exit 1; fi
}

selftest() {
  local w ok=1 rc f
  w=$(mktemp -d)
  mkdir -p "$w/m/A" "$w/m/B" "$w/m/C" "$w/m/D" "$w/m/E" "$w/m/F" "$w/m/G" "$w/m/H" "$w/m/I" "$w/m/J" "$w/m/K" "$w/m/L"
  local g10=(-c:v libx264 -preset ultrafast -g 240 -keyint_min 240 -sc_threshold 0 -pix_fmt yuv420p) # 10 s at 24 fps
  local src=(-f lavfi -i "testsrc2=size=320x180:rate=24:duration=60" -f lavfi -i "sine=frequency=440:duration=60:sample_rate=48000")
  printf '1\n00:00:01,000 --> 00:00:03,000\nhello\n' >"$w/sub.srt"
  printf ';FFMETADATA1\ntitle=Selftest\n[CHAPTER]\nTIMEBASE=1/1\nSTART=0\nEND=30\ntitle=One\n[CHAPTER]\nTIMEBASE=1/1\nSTART=30\nEND=60\ntitle=Two\n' >"$w/meta.txt"
  # A: mkv, 10 s keyframes, ac3 + srt + chapters + attachment -> needs the fix
  "$FFMPEG" -v error "${src[@]}" -i "$w/sub.srt" -i "$w/meta.txt" -map 0:v -map 1:a -map 2:s -map_metadata 3 -map_chapters 3 "${g10[@]}" \
    -c:a ac3 -c:s srt -metadata:s:a:0 language=eng -attach "$w/sub.srt" -metadata:s:t mimetype=application/x-truetype-font "$w/m/A/A.mkv"
  # B: mp4, 10 s keyframes, aac -> needs the fix
  "$FFMPEG" -v error "${src[@]}" -i "$w/sub.srt" -i "$w/meta.txt" -map 0:v -map 1:a -map 2:s -map_chapters 3 "${g10[@]}" -c:a aac -c:s mov_text \
    -movflags +faststart "$w/m/B/B.mp4" # chaptered mp4 with a subtitle
  # C: already every 2 s -> quiet skip
  "$FFMPEG" -v error "${src[@]}" -map 0:v -map 1:a -c:v libx264 -preset ultrafast -g 48 -keyint_min 48 -sc_threshold 0 -c:a aac "$w/m/C/C.mkv"
  # D: hevc -> SKIP-NOT-H264
  "$FFMPEG" -v error "${src[@]}" -map 0:v -map 1:a -c:v libx265 -preset ultrafast -x265-params keyint=240:min-keyint=240 -c:a aac "$w/m/D/D.mkv"
  # E: modified just now -> SKIP-RECENT.  F: old, but not newer than the cutoff.  G: folder with a failed file.
  cp "$w/m/A/A.mkv" "$w/m/E/E.mkv"; cp "$w/m/A/A.mkv" "$w/m/F/F.mkv"; cp "$w/m/A/A.mkv" "$w/m/G/G.mkv"
  : >"$w/m/G/other.failed-ac3"
  cp "$w/m/A/A.mkv" "$w/m/H/H.mkv"; cp "$w/m/H/H.mkv" "$w/m/H/H.mkv.orig-video" # H: backup exists
  # I: old film that media-audio-compat converted (fresh file, old .orig-audio) -> still "old"
  cp "$w/m/A/A.mkv" "$w/m/I/I.mkv"; cp "$w/m/A/A.mkv" "$w/m/I/I.mkv.orig-audio"
  touch -d '10 days ago' "$w/m/I/I.mkv.orig-audio"; touch -d '1 hour ago' "$w/m/I/I.mkv"
  # J: mkv, 3 subtitles, none default, one forced (ffmpeg alone would mark the first as default).
  # K: mkv, 2 subtitles, the second is the default.  L: mp4, 2 subtitles, the second is the default.
  "$FFMPEG" -v error -f lavfi -i color=red:size=64x36 -frames:v 1 "$w/cover.jpg"
  local two=(-i "$w/sub.srt" -i "$w/sub.srt" -map 0:v -map 1:a -map 2:s -map 3:s)
  "$FFMPEG" -v error "${src[@]}" -i "$w/sub.srt" -i "$w/sub.srt" -i "$w/sub.srt" -map 0:v -map 1:a -map 2:s -map 3:s -map 4:s "${g10[@]}" -c:a ac3 -c:s srt \
    -disposition:s:0 -default -disposition:s:1 forced -disposition:s:2 hearing_impaired \
    -attach "$w/cover.jpg" -metadata:s:t:0 mimetype=image/jpeg -metadata:s:t:0 filename=cover.jpg "$w/m/J/J.mkv"
  "$FFMPEG" -v error "${src[@]}" "${two[@]}" "${g10[@]}" -c:a ac3 -c:s srt \
    -disposition:s:0 -default -disposition:s:1 default "$w/m/K/K.mkv"
  "$FFMPEG" -v error "${src[@]}" "${two[@]}" "${g10[@]}" -c:a aac -c:s mov_text \
    -disposition:s:0 -default -disposition:s:1 default "$w/m/L/L.mp4"
  flags() { # file: default, forced, hearing_impaired, attached_pic of every video/audio/subtitle stream
    "$FFPROBE" -v error -show_entries stream=codec_type:stream_disposition=default,forced,hearing_impaired,attached_pic -of csv=p=0 "$1" |
      grep -E '^(video|audio|subtitle)' | tr '\n' ' '
  }
  local jf kf lf
  jf=$(flags "$w/m/J/J.mkv") kf=$(flags "$w/m/K/K.mkv") lf=$(flags "$w/m/L/L.mp4")
  [[ $jf == *"subtitle,0,0,0,0 subtitle,0,1,0,0 subtitle,0,0,1,0 video,0,0,0,1 " && $kf == *"subtitle,0,0,0,0 subtitle,1,0,0,0 " && $lf == *"subtitle,0,0,0,0 subtitle,1,0,0,0 " ]] ||
    { echo "selftest: fixtures wrong: J=$jf K=$kf L=$lf"; ok=0; }
  touch -d '1 hour ago' "$w"/m/J/J.mkv "$w"/m/K/K.mkv "$w"/m/L/L.mp4
  touch -d '1 hour ago' "$w"/m/A/A.mkv "$w"/m/B/B.mp4 "$w"/m/C/C.mkv "$w"/m/D/D.mkv "$w"/m/G/G.mkv "$w"/m/H/H.mkv
  touch -d '10 days ago' "$w/m/F/F.mkv"
  NEWER_THAN=$(date -d '2 days ago' +%FT%T%:z)
  export LIBRARY_ROOTS="$w/m" STATE_DIR="$w/state" WORK_DIR="$w/state/work" OTHER_LOCK="$w/none" MIN_FREE_GB=0 MAX_FILES=0 ONLY_FILE="" \
    NEWER_THAN STOP_AFTER_HOURS=0 MIN_AGE_MINUTES=15
  local before after
  before=$(find "$w/m" -printf '%p %s %T@\n' | sort)
  echo "== plan: must change nothing; I (old .orig-audio) must count as older-than-cutoff (=2 with F)"
  bash "$0" plan 2>&1 | tee "$w/plan.log"
  grep -q 'older-than-cutoff=2 ' "$w/plan.log" || { echo "selftest: .orig-audio did not keep the file old"; ok=0; }
  after=$(find "$w/m" -printf '%p %s %T@\n' | sort)
  [[ $before == "$after" ]] || { echo "selftest: plan changed files"; ok=0; }
  [[ ! -e $w/state ]] || { echo "selftest: plan created state"; ok=0; }
  echo "== STOP_AFTER_HOURS: nothing that cannot finish in time is started"
  local snap2
  snap2=$(find "$w/m" -printf '%p %s %T@\n' | sort)
  rc=0; STOP_AFTER_HOURS=1 ENCODE_SPEED=0.001 bash "$0" apply 2>&1 | tee "$w/stop.log" || rc=$?
  grep -q 'SKIP-NO-TIME' "$w/stop.log" || { echo "selftest: no SKIP-NO-TIME"; ok=0; }
  [[ $snap2 == "$(find "$w/m" -printf '%p %s %T@\n' | sort)" ]] || { echo "selftest: STOP_AFTER_HOURS run changed files"; ok=0; }
  echo "== WORK_DIR inside (or around) the library is refused before anything is written"
  local bad
  for bad in "$w/m" "$w/m/A/work" "$w" relative/work; do
    rc=0; WORK_DIR="$bad" bash "$0" apply >"$w/badwork.log" 2>&1 || rc=$?
    [[ $rc == 1 ]] && grep -q 'FATAL: WORK_DIR' "$w/badwork.log" || { echo "selftest: WORK_DIR=$bad not refused"; ok=0; }
  done
  [[ $snap2 == "$(find "$w/m" -printf '%p %s %T@\n' | sort)" ]] || { echo "selftest: refused run changed the library"; ok=0; }
  # names of everything in the library: no run that fails or stops may add, remove or rename anything
  names() { find "$w/m" -printf '%p %s\n' | sort; }
  local lib0 wa="$w/state/work$w/m/A" wj="$w/state/work$w/m/J"
  lib0=$(names)
  echo "== ffmpeg fails after a partial output: nothing of it in the library"
  # the wrapper also proves that, while encoding, the output is outside the library
  # shellcheck disable=SC2016
  printf '#!/usr/bin/env bash\nout=${!#}\n[[ $out == *.tmp-kf.* ]] || exec "%s" "$@"\necho partial >"$out"\n[[ $out != "%s"/* && -z $(find "%s" -name "*.tmp-kf.*") ]] && echo OUTSIDE-LIBRARY\nif [[ ${KF_TEST_HANG:-} ]]; then sleep 60 & wait; fi\nexit 1\n' "$FFMPEG" "$w/m" "$w/m" >"$w/ffmpeg-partial"
  chmod +x "$w/ffmpeg-partial"
  rc=0; FFMPEG="$w/ffmpeg-partial" ONLY_FILE="$w/m/A/A.mkv" bash "$0" apply >"$w/partial.log" 2>&1 || rc=$?
  cat "$w/partial.log"
  [[ $rc == 1 ]] && grep -q OUTSIDE-LIBRARY "$w/partial.log" || { echo "selftest: temp output was not outside the library"; ok=0; }
  [[ -e $wa/A.failed-kf && $lib0 == "$(names)" ]] || { echo "selftest: ffmpeg failure left something in the library"; ok=0; }
  rm -f "$wa/A.failed-kf"
  echo "== stopped (SIGTERM) while encoding: nothing of it in the library"
  KF_TEST_HANG=1 FFMPEG="$w/ffmpeg-partial" ONLY_FILE="$w/m/A/A.mkv" bash "$0" apply >"$w/term.log" 2>&1 &
  local pid=$! n
  for ((n = 0; n < 300; n++)); do grep -q OUTSIDE-LIBRARY "$w/term.log" && break; sleep 0.2; done
  kill -TERM "$pid"
  rc=0; wait "$pid" || rc=$?
  cat "$w/term.log"
  [[ $rc == 0 && -e $wa/A.failed-kf && $lib0 == "$(names)" ]] || { echo "selftest: stop left something in the library"; ok=0; }
  rm -f "$wa/A.failed-kf"
  echo "== forced verify failure (KF_VERIFY_GAP=0.5) on A: .failed-kf in the work folder, original untouched"
  local sum
  sum=$(sha256sum "$w/m/A/A.mkv")
  rc=0; KF_VERIFY_GAP=0.5 ONLY_FILE="$w/m/A/A.mkv" bash "$0" apply || rc=$?
  [[ $rc == 1 ]] || { echo "selftest: forced failure exited $rc, expected 1"; ok=0; }
  [[ -e $wa/A.failed-kf && $lib0 == "$(names)" && ! -e $w/m/A/A.mkv.orig-video && $(sha256sum "$w/m/A/A.mkv") == "$sum" ]] || { echo "selftest: failure handling wrong"; ok=0; }
  echo "== folder A is now skipped, until its .failed-kf is removed (the apply below retries it)"
  bash "$0" plan >"$w/busy.log" 2>&1
  grep -q "SKIP-FOLDER-BUSY.*$w/m/A/A.mkv" "$w/busy.log" || { echo "selftest: folder with a .failed-kf not skipped"; ok=0; }
  echo "== without the -disposition options the verify must FAIL on J (a changed default flag is a real change)"
  # shellcheck disable=SC2016
  printf '#!/usr/bin/env bash\na=()\nwhile (($#)); do if [[ $1 == -disposition:* ]]; then shift 2; else a+=("$1"); shift; fi; done\nexec "%s" "${a[@]}"\n' "$FFMPEG" >"$w/ffmpeg-nodisp"
  chmod +x "$w/ffmpeg-nodisp"
  sum=$(sha256sum "$w/m/J/J.mkv")
  rc=0; FFMPEG="$w/ffmpeg-nodisp" ONLY_FILE="$w/m/J/J.mkv" bash "$0" apply >"$w/nodisp.log" 2>&1 || rc=$?
  cat "$w/nodisp.log"
  [[ $rc == 1 ]] && grep -q 'verify: subtitle streams differ' "$w/nodisp.log" || { echo "selftest: changed default flag not caught"; ok=0; }
  [[ -e $wj/J.failed-kf && $lib0 == "$(names)" && ! -e $w/m/J/J.mkv.orig-video && $(sha256sum "$w/m/J/J.mkv") == "$sum" ]] || { echo "selftest: J failure handling wrong"; ok=0; }
  rm -f "$wj/J.failed-kf"
  rm -f "$wa/A.failed-kf"
  echo "== apply everything"
  rc=0; bash "$0" apply || rc=$?
  [[ $rc == 0 ]] || { echo "selftest: apply exited $rc"; ok=0; }
  for f in A/A.mkv B/B.mp4 J/J.mkv K/K.mkv L/L.mp4; do
    [[ -e "$w/m/$f.orig-video" ]] || { echo "selftest: no backup for $f"; ok=0; }
  done
  for f in C/C.mkv D/D.mkv E/E.mkv F/F.mkv G/G.mkv H/H.mkv; do
    [[ ! -e "$w/m/$f.orig-video" || $f == H/H.mkv ]] || { echo "selftest: $f must not be touched"; ok=0; }
  done
  [[ $(flags "$w/m/J/J.mkv") == "$jf" && $(flags "$w/m/K/K.mkv") == "$kf" && $(flags "$w/m/L/L.mp4") == "$lf" ]] ||
    { echo "selftest: dispositions changed: J=$(flags "$w/m/J/J.mkv") K=$(flags "$w/m/K/K.mkv") L=$(flags "$w/m/L/L.mp4")"; ok=0; }
  [[ $("$FFPROBE" -v error -select_streams v:1 -show_entries stream_tags=filename,mimetype -of csv=p=0 "$w/m/J/J.mkv") == cover.jpg,image/jpeg ]] ||
    { echo "selftest: cover art name or type lost"; ok=0; }
  for f in A/A.mkv B/B.mp4 J/J.mkv K/K.mkv L/L.mp4; do
    echo "== $f"
    "$FFPROBE" -v error -show_entries stream=index,codec_type,codec_name,channels:stream_disposition=default:stream_tags=language -of compact=p=0 "$w/m/$f"
  done
  [[ $("$FFPROBE" -v error -show_chapters -of csv=p=0 "$w/m/B/B.mp4" | wc -l) == 2 ]] || { echo "selftest: mp4 chapters lost"; ok=0; }
  [[ $("$FFPROBE" -v error -show_chapters -of csv=p=0 "$w/m/A/A.mkv" | wc -l) == 2 ]] || { echo "selftest: chapters lost"; ok=0; }
  [[ $("$FFPROBE" -v error -select_streams t -show_entries stream=codec_name -of csv=p=0 "$w/m/A/A.mkv") == ttf ]] || { echo "selftest: attachment lost"; ok=0; }
  [[ $(grep -abo -e moov -e mdat "$w/m/B/B.mp4" | head -1 | cut -d: -f2) == moov ]] || { echo "selftest: mp4 is not faststart"; ok=0; }
  touch -d '1 hour ago' "$w/m/A/A.mkv" "$w/m/B/B.mp4" "$w/m/J/J.mkv" "$w/m/K/K.mkv" "$w/m/L/L.mp4"
  [[ -z $(find "$w/state/work" -type f) ]] || { echo "selftest: files left in the work folder"; ok=0; }
  [[ -z $(find "$w/m" -name '*.tmp-kf.*' -o -name '*.failed-kf*') ]] || { echo "selftest: temp or failed file in the library"; ok=0; }
  echo "== second apply: nothing left to do"
  bash "$0" apply 2>&1 | tee "$w/second.log"
  grep -q 'converted=0 ' "$w/second.log" || { echo "selftest: second run did something"; ok=0; }
  [[ $(grep -c '"result":"done"' "$w/state/ledger.jsonl") == 5 ]] || { echo "selftest: ledger"; ok=0; }
  cat "$w/state/ledger.jsonl"
  if ((ok)); then echo "SELFTEST PASSED"; else echo "SELFTEST FAILED"; exit 1; fi
}

case ${1:-${MODE:-plan}} in
  plan) run plan ;;
  apply) run apply ;;
  selftest) selftest ;;
  *) die "usage: keyframe-compat.sh plan|apply|selftest (or MODE=...)" ;;
esac
