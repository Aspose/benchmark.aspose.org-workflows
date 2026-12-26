# Upload a release to its bucket, for the deploy workflows. Source it, then call:
#   upload_release <site folder> <bucket> <storage endpoint>
# A shell function, not a program: on the deploy runner `aws` is a shell script.
# The source of this file is tools/workflows/scripts/s3_upload.sh in the
# benchmark repository; its tests are there.

# Pages must reach readers soon after a deploy. Other files keep what the CDN gives them.
HTML_CACHE_CONTROL="public, max-age=300"

upload_release() {
  local site="$1" bucket="$2" endpoint="$3"
  # An empty folder with --delete would empty the bucket.
  if [ -z "$site" ] || [ ! -d "$site" ] || [ -z "$(ls -A "$site")" ]; then
    echo "::error::there is no extracted release to upload."
    return 1
  fi
  if [ -z "$bucket" ] || [ -z "$endpoint" ]; then
    echo "::error::the bucket or storage endpoint variable is not set."
    return 1
  fi
  # Other files first, then the pages, then the deletions. Every file is copied:
  # site-build stamps every file 2026-01-01, so `s3 sync` alone skips a changed
  # file of the same size. The last sync finds them up to date and leaves them.
  aws s3 cp "$site" "s3://$bucket" --recursive --exclude "*.html" --exclude "*.htm" \
    --endpoint-url "$endpoint" --only-show-errors &&
  aws s3 cp "$site" "s3://$bucket" --recursive --exclude "*" --include "*.html" --include "*.htm" \
    --cache-control "$HTML_CACHE_CONTROL" \
    --endpoint-url "$endpoint" --only-show-errors &&
  aws s3 sync "$site" "s3://$bucket" --delete \
    --endpoint-url "$endpoint" --only-show-errors
}
