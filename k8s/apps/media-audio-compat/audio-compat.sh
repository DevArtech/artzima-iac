#!/usr/bin/env bash
# audio-compat: add a Dolby Digital (AC3) track to videos whose ONLY audio is a format the Roku can't
# play (DTS, DTS-HD MA, TrueHD, multichannel FLAC/PCM...). docs/audio-compat.md.
#
# Runs as the CronJob media/media-audio-compat (k8s/apps/media-audio-compat/), image jellyfin/jellyfin
# (jellyfin-ffmpeg). Bash + coreutils + ffmpeg/ffprobe only.
#
# Modes (first argument):
#   audit     read-only: one TSV line per video file (class, size, path, details). Also run on the
#             Jellyfin LXC (read-only mount) for the audit, so audit and job classify the same way.
#   plan      read-only: what "apply" would do, in the order it would do it.
#   apply     ONE FILE AT A TIME, smallest first: build <stem>.tmp-ac3.mkv beside the original,
#             verify it, then swap by RENAME: original -> <file>.orig-audio, tmp -> <file>.
#             Never deletes, never overwrites. Stops on the first unexpected error.
#   selftest  makes synthetic files under /tmp and runs plan/apply on them (no library access).
#
# Classes:
#   OK         at least one Roku-safe audio stream (AAC, AC3, EAC3, MP3; or stereo/mono FLAC, PCM,
#              Opus, Vorbis, MP2, ALAC). Nothing to do; files this tool converted land here.
#   NEEDS-AC3  Matroska, every audio stream convertible but unsafe, one language, ordinary streams.
#   SPECIAL    anything else (other container, no audio, unknown codec, data streams, several video
#              streams, several audio languages, ffprobe error): listed, never touched.
#
# Knobs (env; ConfigMap media-audio-compat-control): ENABLED, MODE, MAX_FILES, ONLY_FILE, MIN_FREE_GB,
# MIN_AGE_MINUTES, READRATE, STOP_AFTER_HOURS, LIBRARY_ROOTS, STATE_DIR. EXCLUDE_DIRS comes from the
# optional hand-made ConfigMap media-audio-compat-exclude (NOT in git: library titles are private).
#
# Safety: never deletes; never overwrites (ffmpeg -n, mv --no-clobber + checks); swaps only after
# verification (streams, duration +-1 s, size, 5 min decode test of the new track: exit 0, no decode
# errors, not silent, not >10 dB quieter than its source); skips files modified in the last
# MIN_AGE_MINUTES, folders holding any *.tmp-ac3.mkv / *.failed-ac3 (or media-keyframe-compat's *.tmp-kf.* / *.failed-kf), files with a .orig-audio; needs
# free space >= 2x the file and >= MIN_FREE_GB; one file at a time, nice 15 (optional ffmpeg -readrate).
# Flux postBuild substitution is disabled for this ConfigMap (kustomization.yaml): shell dollars are safe.
set -Eeuo pipefail
shopt -s nocasematch
umask 002

FFMPEG=${FFMPEG:-/usr/lib/jellyfin-ffmpeg/ffmpeg}
FFPROBE=${FFPROBE:-/usr/lib/jellyfin-ffmpeg/ffprobe}
LIBRARY_ROOTS=${LIBRARY_ROOTS:-/data/media/movies /data/media/tv}
EXCLUDE_DIRS=${EXCLUDE_DIRS:-}          # newline-separated absolute folders, never touched
STATE_DIR=${STATE_DIR:-/data/audio-compat}
MAX_FILES=${MAX_FILES:-0}               # 0 = no limit
ONLY_FILE=${ONLY_FILE:-}                # process just this path
MIN_FREE_GB=${MIN_FREE_GB:-500}
MIN_AGE_MINUTES=${MIN_AGE_MINUTES:-15}
READRATE=${READRATE:-0}                 # ffmpeg -readrate (x realtime) for the build; 0 = unlimited
STOP_AFTER_HOURS=${STOP_AFTER_HOURS:-0} # do not START a new file after this; 0 = no limit
DECODE_SECONDS=${DECODE_SECONDS:-300}
VIDEO_EXT_RE='\.(mkv|mp4|avi|m4v|mov|ts|wmv)$'
SAFE_ANY=" aac ac3 eac3 mp3 "
SAFE_STEREO=" flac alac opus vorbis mp2 "            # + pcm_*: fine up to 2 channels
CONVERTIBLE=" dts truehd mlp flac alac opus vorbis " # + pcm_*: what we can turn into AC3

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*" >&2; }
die() {
  log "FATAL: $*"
  log "FATAL: nothing was deleted or overwritten. See docs/audio-compat.md (Troubleshooting)."
  exit 1
}

# ------------------------------------------------------------------------------------------ probe
# probe FILE PREFIX: fills the global assoc array P with ffprobe's flat output, keys prefixed.
declare -A P
probe() {
  local file=$1 pre=$2 out line key val
  out=$("$FFPROBE" -v error -of flat=s=. \
    -show_entries "format=duration,format_name,size:stream=index,codec_type,codec_name,profile,channels,channel_layout,width,height,pix_fmt:stream_disposition=default,attached_pic:stream_tags=language,title" \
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
}
sp() { printf '%s' "${P["$1streams.stream.$2.$3"]:-}"; } # sp PREFIX INDEX FIELD

is_pcm() { [[ $1 == pcm_* ]]; }
audio_safe() { # codec channels
  [[ $SAFE_ANY == *" $1 "* ]] && return 0
  if [[ ${2:-0} -le 2 && ${2:-0} -ge 1 ]]; then
    [[ $SAFE_STEREO == *" $1 "* ]] && return 0
    is_pcm "$1" && return 0
  fi
  return 1
}
audio_convertible() { [[ $CONVERTIBLE == *" $1 "* ]] || is_pcm "$1"; }
profile_rank() { # higher = better source for the downmix/encode
  case "$1|$2" in
    truehd*|mlp*) echo 4 ;;
    "dts|DTS-HD MA"*|"dts|DTS:X"*|flac*|pcm_*|alac*) echo 3 ;;
    "dts|DTS-HD HRA"*|"dts|DTS-ES"*) echo 2 ;;
    *) echo 1 ;;
  esac
}

# classify FILE: sets CLASS REASON BEST(audio-relative index) AUD SUBS VCODEC CONTAINER DUR NAUD
classify() {
  local file=$1 i t c ch lang title dflt k nvid=0 safe=0 bad="" langs="" a=0 best=-1 bscore=-1 score
  CLASS="" REASON="" BEST=-1 AUD="" SUBS="" VCODEC="" CONTAINER="" DUR="" NAUD=0
  for k in "${!P[@]}"; do [[ $k == o.* ]] && unset 'P[$k]'; done
  if ! probe "$file" o. 2>/dev/null; then CLASS=SPECIAL REASON="ffprobe failed"; return; fi
  CONTAINER=${P[o.format.format_name]:-?}
  DUR=${P[o.format.duration]:-}
  for ((i = 0; i < ${P[o.n]}; i++)); do
    t=$(sp o. "$i" codec_type) c=$(sp o. "$i" codec_name)
    case $t in
      video)
        if [[ $(sp o. "$i" disposition.attached_pic) == 1 ]]; then continue; fi
        nvid=$((nvid + 1)); VCODEC+="${VCODEC:+,}$c" ;;
      audio)
        ch=$(sp o. "$i" channels) lang=$(sp o. "$i" tags.language) title=$(sp o. "$i" tags.title)
        dflt=$(sp o. "$i" disposition.default)
        AUD+="${AUD:+; }a$a:$c${P[o.streams.stream.$i.profile]:+ ($(sp o. "$i" profile))} ${ch}ch ${lang:-und}"
        if [[ $dflt == 1 ]]; then AUD+=" default"; fi
        if audio_safe "$c" "$ch"; then safe=1; fi
        if ! audio_convertible "$c"; then bad+="${bad:+,}audio codec $c"; fi
        if [[ $title != *commentary* ]]; then
          if [[ -n $lang && $lang != und && " $langs " != *" $lang "* ]]; then langs+="${langs:+ }$lang"; fi
          # best = most channels, then lossless rank, then default flag, then first
          score=$(( ${ch:-0} * 100 + $(profile_rank "$c" "$(sp o. "$i" profile)") * 10 + ${dflt:-0} ))
          if ((score > bscore)); then bscore=$score best=$a; fi
        fi
        a=$((a + 1)) ;;
      subtitle) SUBS+="${SUBS:+,}$c" ;;
      attachment) ;;
      *) bad+="${bad:+,}$t stream ($c)" ;;
    esac
    if [[ -z $c || $c == none ]]; then bad+="${bad:+,}$t stream $i has no codec"; fi
  done
  NAUD=$a
  if ((a == 0)); then CLASS=SPECIAL REASON="no audio stream"; return; fi
  if ((safe)); then CLASS=OK REASON="has a Roku-safe audio stream"; return; fi
  if ((best < 0)); then best=0; fi # every track titled commentary: take the first
  BEST=$best
  if [[ $CONTAINER != *matroska* || ! $file =~ \.mkv$ ]]; then CLASS=SPECIAL REASON="needs AC3 but container is $CONTAINER, not mkv"; return; fi
  if [[ -n $bad ]]; then CLASS=SPECIAL REASON="needs AC3 but odd streams: $bad"; return; fi
  if ((nvid != 1)); then CLASS=SPECIAL REASON="needs AC3 but $nvid video streams"; return; fi
  if [[ $langs == *" "* ]]; then CLASS=SPECIAL REASON="needs AC3 but several audio languages ($langs): which one?"; return; fi
  if [[ -z $DUR || ${DUR%.*} -lt 1 ]]; then CLASS=SPECIAL REASON="needs AC3 but no duration"; return; fi
  CLASS=NEEDS-AC3 REASON="no Roku-safe audio"
}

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
# list_files: NUL-separated "size<TAB>path", smallest first. Skips folders named sample(s), extra(s),
# trailer(s), our own temp/backup names and EXCLUDE_DIRS.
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
  line="{\"time\":$(js "$(date -u +%FT%TZ)"),\"run\":$(js "$RUN"),\"result\":$(js "$1"),\"file\":$(js "$2")"
  shift 2
  while (($#)); do line+=",$(js "$1"):$(js "$2")"; shift 2; done
  printf '%s}\n' "$line" >>"$STATE_DIR/ledger.jsonl"
}

# --------------------------------------------------------------------------------------- one file
layout_name() { # out_channels source_layout
  case $1 in
    6) echo 5.1 ;; 5) echo 5.0 ;; 2) echo 2.0 ;; 1) echo 1.0 ;;
    *) local l=${2%(*}; [[ $l =~ ^[0-9]\.[0-9]$ ]] && echo "$l" || echo "${1}ch" ;;
  esac
}
bitrate_for() { case $1 in 6) echo 640k ;; 3|4|5) echo 448k ;; 2) echo 192k ;; *) echo 96k ;; esac; }

decode_test() { # file audio_index start: decode DECODE_SECONDS of one audio stream; sets MV DRC DERR
  local errf
  errf=$(mktemp)
  DRC=0
  nice -n 15 "$FFMPEG" -nostdin -hide_banner -nostats -loglevel level+info -ss "$3" -t "$DECODE_SECONDS" \
    -i "$1" -map "0:a:$2" -af volumedetect -f null - 2>"$errf" || DRC=$?
  MV=$(sed -n 's/.*mean_volume: \(-\{0,1\}[0-9.]*\) dB.*/\1/p' "$errf" | tail -1)
  MV=${MV:-none}
  DERR=$(grep -E '\[(error|fatal|panic)\]' "$errf" | head -3 | tr '\n' ' ' || true)
  rm -f -- "$errf"
}

fail_file() { # file tmp message: keep the half-made file under a name Jellyfin ignores, then stop
  local f=$1 tmp=$2 msg=$3 kept=""
  if [[ -e $tmp ]]; then
    kept="${tmp%.tmp-ac3.mkv}.failed-ac3"
    if [[ -e $kept ]]; then kept="$kept.$RUN"; fi
    mv -T --no-clobber -- "$tmp" "$kept" || true
    if [[ -e $tmp ]]; then kept="(rename failed, still $tmp)"; fi
  fi
  ledger failed "$f" error "$msg" kept "$kept"
  die "$f: $msg${kept:+ (unfinished output kept as $kept)}"
}

CURRENT_TMP="" CURRENT_FILE="" FF_PID=""
on_term() {
  log "stop requested (SIGTERM)"
  if [[ -n $FF_PID ]]; then kill "$FF_PID" 2>/dev/null || true; wait "$FF_PID" 2>/dev/null || true; fi
  if [[ -n $CURRENT_TMP && -e $CURRENT_TMP ]]; then fail_file "$CURRENT_FILE" "$CURRENT_TMP" "interrupted"; fi
  exit 143
}

process() { # file size; sets RESULT=done|skipped (called without ||, so set -e holds)
  local f=$1 size=$2 dir base stem tmp orig st0 st1 age avail need best n ch och lay br title lang
  local mid t0 vnew vold
  dir=$(dirname -- "$f") base=$(basename -- "$f") stem=${base%.*}
  tmp="$dir/$stem.tmp-ac3.mkv" orig="$f.orig-audio"
  st0=$(stat -c '%s %Y %i' -- "$f")
  age=$(( $(date +%s) - $(stat -c %Y -- "$f") ))
  if ((age < MIN_AGE_MINUTES * 60)); then log "SKIP (modified ${age}s ago) $f"; ledger skipped-recent "$f"; RESULT=skipped; return 0; fi
  # Any temp/failed output in the folder (ours or someone's hand-made one): leave the folder alone.
  local busy
  # (also media-keyframe-compat's *.tmp-kf.* / *.failed-kf*: the two tools edit the same files)
  busy=$(find "$dir" -maxdepth 1 \( -name '*.tmp-ac3.mkv' -o -name '*.failed-ac3*' -o -name '*.tmp-kf.*' -o -name '*.failed-kf*' \) -print -quit)
  if [[ -n $busy ]]; then log "SKIP (temp/failed file in folder: $busy) $f"; ledger skipped-tmp-exists "$f" tmp "$busy"; RESULT=skipped; return 0; fi
  if [[ -e $orig ]]; then log "SKIP (backup already exists: $orig) $f"; ledger skipped-orig-exists "$f"; RESULT=skipped; return 0; fi
  avail=$(df -B1 --output=avail -- "$dir" | tail -1 | tr -d ' ')
  need=$(( size * 2 > MIN_FREE_GB * 1000000000 ? size * 2 : MIN_FREE_GB * 1000000000 ))
  if ((avail < size * 2 || avail < MIN_FREE_GB * 1000000000)); then
    ledger stopped-low-space "$f" avail_bytes "$avail" need_bytes "$need"
    die "free space $((avail / 1000000000)) GB < needed $((need / 1000000000)) GB (2x file and >= $MIN_FREE_GB GB)"
  fi

  best=$BEST n=$NAUD
  local si
  si=$(audio_stream_index o. "$best")
  ch=$(sp o. "$si" channels) lay=$(sp o. "$si" channel_layout) lang=$(sp o. "$si" tags.language)
  och=$(( ch > 6 ? 6 : ch ))
  br=$(bitrate_for "$och")
  title="Dolby Digital $(layout_name "$och" "$lay")"
  local args=(-nostdin -hide_banner -nostats -loglevel warning -n)
  if [[ $READRATE != 0 ]]; then args+=(-readrate "$READRATE"); fi
  # Order: every original stream except attachments (same order), the new AC3, then attachments
  # (Matroska muxer refuses an attachment stream before other streams).
  args+=(-i "$f" -map 0 -map -0:t -map "0:a:$best" -map "0:t?" -c:v copy -c:s copy -c:t copy -map_metadata 0 -map_chapters 0
    -max_muxing_queue_size 4096)
  local i
  for ((i = 0; i < n; i++)); do args+=("-c:a:$i" copy "-disposition:a:$i" "-default"); done
  args+=("-c:a:$n" ac3 "-b:a:$n" "$br" "-ac:a:$n" "$och"
    "-metadata:s:a:$n" "title=$title" "-metadata:s:a:$n" "language=${lang:-und}")
  local tag
  for tag in BPS NUMBER_OF_BYTES NUMBER_OF_FRAMES DURATION _STATISTICS_TAGS _STATISTICS_WRITING_APP _STATISTICS_WRITING_DATE_UTC; do
    args+=("-metadata:s:a:$n" "$tag=" "-metadata:s:a:$n" "$tag-eng=")
  done
  args+=("-disposition:a:$n" default -f matroska "$tmp")

  log "BUILD $f ($((size / 1000000)) MB): a:$best $(sp o. "$si" codec_name) ${ch}ch -> ac3 ${och}ch $br '$title'"
  t0=$(date +%s)
  CURRENT_TMP=$tmp CURRENT_FILE=$f
  local rc=0
  nice -n 15 "$FFMPEG" "${args[@]}" &
  FF_PID=$!
  wait "$FF_PID" || rc=$?
  FF_PID=""
  if ((rc != 0)); then fail_file "$f" "$tmp" "ffmpeg exit $rc while building"; fi

  # ---- verify
  for k in "${!P[@]}"; do [[ $k == n.* ]] && unset 'P[$k]'; done
  probe "$tmp" n. || fail_file "$f" "$tmp" "ffprobe of the new file failed"
  if ((${P[n.n]} != ${P[o.n]} + 1)); then fail_file "$f" "$tmp" "stream count ${P[n.n]}, expected $((${P[o.n]} + 1))"; fi
  local order=() last j fld
  for ((i = 0; i < ${P[o.n]}; i++)); do [[ $(sp o. "$i" codec_type) == attachment ]] || order+=("$i"); done
  last=${#order[@]}
  order+=(new)
  for ((i = 0; i < ${P[o.n]}; i++)); do [[ $(sp o. "$i" codec_type) != attachment ]] || order+=("$i"); done
  for ((j = 0; j < ${#order[@]}; j++)); do
    i=${order[$j]}
    [[ $i == new ]] && continue
    for fld in codec_type codec_name width height pix_fmt channels tags.language; do
      if [[ $(sp o. "$i" $fld) != "$(sp n. "$j" $fld)" ]]; then
        fail_file "$f" "$tmp" "stream $i -> $j $fld changed: '$(sp o. "$i" $fld)' -> '$(sp n. "$j" $fld)'"
      fi
    done
    if [[ $(sp n. "$j" codec_type) == audio && $(sp n. "$j" disposition.default) != 0 ]]; then
      fail_file "$f" "$tmp" "old audio stream $i is still default"
    fi
  done
  [[ $(sp n. "$last" codec_type) == audio && $(sp n. "$last" codec_name) == ac3 ]] || fail_file "$f" "$tmp" "new stream $last is not ac3"
  [[ $(sp n. "$last" channels) == "$och" ]] || fail_file "$f" "$tmp" "ac3 has $(sp n. "$last" channels) channels, expected $och"
  [[ $(sp n. "$last" disposition.default) == 1 ]] || fail_file "$f" "$tmp" "ac3 is not the default track"
  [[ $(sp n. "$last" tags.language) == "${lang:-und}" || ( -z $lang && -z $(sp n. "$last" tags.language) ) ]] ||
    fail_file "$f" "$tmp" "ac3 language '$(sp n. "$last" tags.language)', expected '${lang:-und}'"
  local d0=${P[o.format.duration]} d1=${P[n.format.duration]:-0}
  awk -v a="$d0" -v b="$d1" 'BEGIN { d = a - b; if (d < 0) d = -d; exit !(d <= 1) }' ||
    fail_file "$f" "$tmp" "duration $d1 s vs original $d0 s"
  local nsize exp lo hi
  nsize=$(stat -c %s -- "$tmp")
  exp=$(awk -v d="$d0" -v b="${br%k}" 'BEGIN { printf "%d", d * b * 1000 / 8 }')
  lo=$(( size * 98 / 100 + exp / 2 )) hi=$(( size * 102 / 100 + exp * 3 / 2 + 67108864 ))
  if ((nsize < lo || nsize > hi)); then fail_file "$f" "$tmp" "size $nsize outside $lo..$hi (original $size + ~$exp ac3)"; fi
  mid=$(awk -v d="$d0" -v s="$DECODE_SECONDS" 'BEGIN { x = d / 2 - s / 2; if (x < 0) x = 0; printf "%d", x }')
  decode_test "$tmp" "$n" "$mid"
  vnew=$MV
  if ((DRC != 0)); then fail_file "$f" "$tmp" "decode test of the ac3 track: ffmpeg exit $DRC $DERR"; fi
  if [[ -n $DERR ]]; then fail_file "$f" "$tmp" "decode errors in the ac3 track: $DERR"; fi
  if [[ $vnew == none ]]; then fail_file "$f" "$tmp" "decode test printed no mean_volume"; fi
  if awk -v v="$vnew" 'BEGIN { exit !(v <= -90) }'; then fail_file "$f" "$tmp" "ac3 track is SILENT (mean_volume $vnew dB)"; fi
  decode_test "$f" "$best" "$mid"
  vold=$MV
  if [[ $vold != none ]] && awk -v o="$vold" -v v="$vnew" 'BEGIN { exit !(o > -60 && v < o - 10) }'; then
    fail_file "$f" "$tmp" "ac3 track much quieter than the source ($vnew dB vs $vold dB)"
  fi

  # ---- swap by rename (never delete, never overwrite)
  st1=$(stat -c '%s %Y %i' -- "$f")
  [[ $st0 == "$st1" ]] || fail_file "$f" "$tmp" "original changed while building ($st0 -> $st1)"
  [[ ! -e $orig ]] || fail_file "$f" "$tmp" "$orig appeared while building"
  mv -T --no-clobber -- "$f" "$orig" || true
  if [[ -e $f || ! -e $orig ]]; then fail_file "$f" "$tmp" "rename of the original to .orig-audio failed"; fi
  mv -T --no-clobber -- "$tmp" "$f" || true
  if [[ -e $tmp || ! -e $f ]]; then
    mv -T --no-clobber -- "$orig" "$f" || true
    fail_file "$f" "$tmp" "rename of the new file into place failed (original renamed back)"
  fi
  CURRENT_TMP="" CURRENT_FILE=""
  # re-check what Jellyfin will now see
  for k in "${!P[@]}"; do [[ $k == n.* ]] && unset 'P[$k]'; done
  probe "$f" n. || die "$f: ffprobe after the swap failed (backup is $orig)"
  local secs=$(( $(date +%s) - t0 ))
  log "DONE  $f in ${secs}s: +$(( (nsize - size) / 1000000 )) MB, ac3 mean_volume $vnew dB (source $vold dB), backup $orig"
  ledger "done" "$f" orig_bytes "$size" new_bytes "$nsize" added "ac3 ${och}ch $br" title "$title" \
    source "a:$best $(sp o. "$si" codec_name) ${ch}ch" language "${lang:-und}" duration_s "$d0" \
    mean_volume_db "$vnew" source_mean_volume_db "$vold" seconds "$secs" backup "$orig"
  RESULT="done"
}
audio_stream_index() { # prefix audio_index -> absolute stream index
  local i a=0
  for ((i = 0; i < ${P[${1}n]}; i++)); do
    if [[ $(sp "$1" "$i" codec_type) == audio ]]; then
      if ((a == $2)); then echo "$i"; return; fi
      a=$((a + 1))
    fi
  done
  return 1
}

# ------------------------------------------------------------------------------------------ modes
audit() {
  local size f best
  printf 'class\tsize_bytes\tpath\tcontainer\tvideo\taudio\tsubtitles\treason\tbest_audio\tbest_channels\tduration_s\n'
  while IFS=$'\t' read -r -d '' size f; do
    [[ $f =~ $VIDEO_EXT_RE ]] || continue
    [[ $f == *.tmp-ac3.mkv ]] && continue
    if excluded "$f"; then printf 'EXCLUDED\t%s\t%s\t\t\t\t\texcluded folder\t\t\t\n' "$size" "$f"; continue; fi
    classify "$f"
    best=""
    if ((BEST >= 0)); then best=$(audio_stream_index o. "$BEST"); fi
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$CLASS" "$size" "$f" "$CONTAINER" "$VCODEC" "$AUD" "$SUBS" "$REASON" \
      "$( ((BEST >= 0)) && echo "a:$BEST")" "${best:+$(sp o. "$best" channels)}" "$DUR"
  done < <(list_files)
}

run() {
  local mode=$1 size f ndone=0 skipped=0 seen=0 deadline=0
  RUN=$(date -u +%Y%m%dT%H%M%SZ)
  if [[ ${ENABLED:-true} != true ]]; then log "ENABLED=${ENABLED:-} : kill switch, nothing done"; return 0; fi
  [[ -x $FFMPEG && -x $FFPROBE ]] || die "ffmpeg/ffprobe not found at $FFMPEG / $FFPROBE"
  if [[ $STOP_AFTER_HOURS != 0 ]]; then deadline=$(( $(date +%s) + STOP_AFTER_HOURS * 3600 )); fi
  if [[ $mode == apply ]]; then
    # media-keyframe-compat (03:00) edits the same files: never run at once
    if [[ -e ${KF_LOCK:-/data/keyframe-compat/lock} ]]; then
      die "media-keyframe-compat is running (${KF_LOCK:-/data/keyframe-compat/lock} exists). The two tools never run at once. Try again later."
    fi
    mkdir -p -- "$STATE_DIR"
    if ! mkdir -- "$STATE_DIR/lock" 2>/dev/null; then
      die "another run holds $STATE_DIR/lock ($(cat "$STATE_DIR/lock/owner" 2>/dev/null)). If no job is running, remove that folder by hand."
    fi
    echo "run $RUN pod ${HOSTNAME:-?}" >"$STATE_DIR/lock/owner"
    trap 'rm -f -- "$STATE_DIR/lock/owner"; rmdir -- "$STATE_DIR/lock" 2>/dev/null || true' EXIT
    trap on_term TERM INT
  fi
  log "run $RUN mode=$mode roots='$LIBRARY_ROOTS' max_files=$MAX_FILES only='${ONLY_FILE}' min_free=${MIN_FREE_GB}GB readrate=$READRATE"
  while IFS=$'\t' read -r -d '' size f; do
    [[ $f =~ \.mkv$ ]] || continue          # only Matroska can be NEEDS-AC3
    [[ $f == *.tmp-ac3.mkv || $f == *.tmp-kf.* ]] && continue
    if [[ -n $ONLY_FILE && $f != "$ONLY_FILE" ]]; then continue; fi
    excluded "$f" && continue
    seen=$((seen + 1))
    classify "$f"
    [[ $CLASS == NEEDS-AC3 ]] || continue
    if [[ $mode == plan ]]; then
      printf 'WOULD %s MB\t%s\t[%s] best a:%s\n' "$((size / 1000000))" "$f" "$AUD" "$BEST"
      ndone=$((ndone + 1))
    else
      if ((deadline && $(date +%s) > deadline)); then log "STOP_AFTER_HOURS reached; the next run continues"; break; fi
      RESULT=""
      process "$f" "$size"
      if [[ $RESULT == "done" ]]; then ndone=$((ndone + 1)); else skipped=$((skipped + 1)); fi
    fi
    if ((MAX_FILES > 0 && ndone >= MAX_FILES)); then log "MAX_FILES=$MAX_FILES reached"; break; fi
  done < <(list_files)
  if [[ -n $ONLY_FILE && $seen == 0 ]]; then die "ONLY_FILE $ONLY_FILE not found in the library roots"; fi
  log "run $RUN finished: $([[ $mode == plan ]] && echo would-process || echo "done")=$ndone skipped=$skipped mkv-seen=$seen"
  log "Jellyfin picks up the changed files at its next scheduled library scan (no API key here by design)."
}

selftest() {
  local w f
  w=$(mktemp -d)
  mkdir -p "$w/media/movies/A (2001)" "$w/media/movies/B (2002)" "$w/media/movies/C (2003)" \
    "$w/media/movies/D (2004)" "$w/media/tv/S/Season 01" "$w/media/movies/Keep (2005)" "$w/media/movies/E (2006)/extras"
  local src=(-f lavfi -i "testsrc2=size=320x180:rate=24:duration=30" -f lavfi -i "sine=frequency=440:duration=30:sample_rate=48000")
  printf '1\n00:00:01,000 --> 00:00:03,000\nhello\n' >"$w/sub.srt"
  printf ';FFMETADATA1\ntitle=Selftest\n[CHAPTER]\nTIMEBASE=1/1\nSTART=0\nEND=15\ntitle=One\n[CHAPTER]\nTIMEBASE=1/1\nSTART=15\nEND=30\ntitle=Two\n' >"$w/meta.txt"
  # A: DTS 5.1 + srt + chapters + attachment -> NEEDS-AC3
  "$FFMPEG" -v error "${src[@]}" -i "$w/sub.srt" -i "$w/meta.txt" -map 0:v -map 1:a -map 2:s -map_metadata 3 -map_chapters 3 -c:v libx264 -preset ultrafast \
    -c:a dca -strict -2 -ac 6 -c:s srt -metadata:s:a:0 language=eng -metadata:s:a:0 title="DTS 5.1" \
    -attach "$w/sub.srt" -metadata:s:t mimetype=application/x-truetype-font "$w/media/movies/A (2001)/A.mkv"
  # B: 7.1 PCM + stereo DTS commentary -> NEEDS-AC3, downmix to 5.1
  "$FFMPEG" -v error "${src[@]}" -map 0:v -map 1:a -map 1:a -c:v libx264 -preset ultrafast -c:a:0 pcm_s16le -ac:a:0 8 \
    -c:a:1 dca -strict -2 -ac:a:1 2 -metadata:s:a:1 title=Commentary "$w/media/movies/B (2002)/B.mkv"
  # C: AAC -> OK
  "$FFMPEG" -v error "${src[@]}" -map 0:v -map 1:a -c:v libx264 -preset ultrafast -c:a aac "$w/media/movies/C (2003)/C.mkv"
  # D: DTS eng + DTS fre -> SPECIAL
  "$FFMPEG" -v error "${src[@]}" -map 0:v -map 1:a -map 1:a -c:v libx264 -preset ultrafast -c:a dca -strict -2 -ac 6 \
    -metadata:s:a:0 language=eng -metadata:s:a:1 language=fre "$w/media/movies/D (2004)/D.mkv"
  # TV episode with DTS -> NEEDS-AC3; excluded folder and extras -> untouched
  "$FFMPEG" -v error "${src[@]}" -map 0:v -map 1:a -c:v libx264 -preset ultrafast -c:a dca -strict -2 -ac 6 "$w/media/tv/S/Season 01/S01E01.mkv"
  cp "$w/media/tv/S/Season 01/S01E01.mkv" "$w/media/movies/Keep (2005)/Keep.mkv"
  cp "$w/media/tv/S/Season 01/S01E01.mkv" "$w/media/movies/E (2006)/extras/x.mkv"
  touch -d '1 hour ago' "$w"/media/movies/*/*.mkv "$w/media/tv/S/Season 01/S01E01.mkv"
  export LIBRARY_ROOTS="$w/media/movies $w/media/tv" STATE_DIR="$w/state" MIN_FREE_GB=0 DECODE_SECONDS=10 \
    EXCLUDE_DIRS="$w/media/movies/Keep (2005)" READRATE=0 MAX_FILES=0 ONLY_FILE=""
  bash "$0" audit | cut -f1,3,8
  bash "$0" apply
  bash "$0" apply # idempotent: nothing left
  local ok=1
  for f in "A (2001)/A.mkv" "B (2002)/B.mkv"; do
    [[ -e "$w/media/movies/$f.orig-audio" ]] || { echo "selftest: no backup for $f"; ok=0; }
  done
  [[ -e "$w/media/tv/S/Season 01/S01E01.mkv.orig-audio" ]] || { echo "selftest: tv not done"; ok=0; }
  for f in "C (2003)/C.mkv" "D (2004)/D.mkv" "Keep (2005)/Keep.mkv" "E (2006)/extras/x.mkv"; do
    [[ ! -e "$w/media/movies/$f.orig-audio" ]] || { echo "selftest: $f must not be touched"; ok=0; }
  done
  for f in "A (2001)/A.mkv" "B (2002)/B.mkv"; do
    echo "== $f"
    "$FFPROBE" -v error -show_entries stream=index,codec_type,codec_name,channels:stream_disposition=default:stream_tags=language,title \
      -of compact=p=0 "$w/media/movies/$f"
  done
  [[ $("$FFPROBE" -v error -show_chapters -of csv=p=0 "$w/media/movies/A (2001)/A.mkv" | wc -l) == 2 ]] || { echo "selftest: chapters lost"; ok=0; }
  [[ $("$FFPROBE" -v error -select_streams t -show_entries stream=codec_name -of csv=p=0 "$w/media/movies/A (2001)/A.mkv") == ttf ]] || { echo "selftest: attachment lost"; ok=0; }
  [[ $(grep -c '"result":"done"' "$w/state/ledger.jsonl") == 3 ]] || { echo "selftest: ledger"; ok=0; }
  cat "$w/state/ledger.jsonl"
  if ((ok)); then echo "SELFTEST PASSED"; else echo "SELFTEST FAILED"; exit 1; fi
}

case ${1:-${MODE:-plan}} in
  audit) audit ;;
  plan) run plan ;;
  apply) run apply ;;
  selftest) selftest ;;
  *) die "usage: audio-compat.sh audit|plan|apply|selftest (or MODE=...)" ;;
esac
