FROM python:3.15-slim@sha256:0f67aa500f18586fe4e9bb124c4431661e28e5254fddab76027fc8b8fc751b8a

# ffmpeg (and ffprobe, same package) for yt-dlp. Most youtube formats are
# delivered as separate video and audio streams -- the archive manager asks for
# bestvideo+bestaudio -- and yt-dlp aborts the download outright rather than
# degrading when it has nothing to merge them with:
#   ERROR: You have requested merging of multiple formats but ffmpeg is not installed
# `upgrade` pulls Debian security fixes published since the base tag was built (Renovate's
# digest pin rebuilds on a base refresh; this covers a tag that lags the repos).
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# Javascript runtime for yt-dlp's EJS support, which solves youtube's JS
# challenges. Without one yt-dlp warns "some formats may be missing" and silently
# drops the formats behind a challenge. Deno is yt-dlp's default runtime and this
# image publishes just the binary, multi-arch, so it copies straight in.
# https://github.com/yt-dlp/yt-dlp/wiki/EJS
COPY --from=denoland/deno:bin-2.5.4@sha256:1245e9856180be858aebeefdff2c3b98dc01e8ea667b48f4fb64647dc56bb61d /deno /usr/local/bin/deno

WORKDIR /app

COPY . .
RUN pip install --no-cache-dir .

VOLUME ["/data", "/podcasts", "/config"]

ENTRYPOINT ["hathor"]
CMD ["--help"]
