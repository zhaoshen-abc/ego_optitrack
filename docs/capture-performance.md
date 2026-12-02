# Frame-loss diagnosis

Recording preserves the camera's native MJPEG frames without preview re-encoding.
Preview admission is limited to 10 fps while idle and 4 fps while recording.
Optional preview work skips busy UI locks; this does not discard recording frames.
Delivery parsing yields between batches, and HDF5 writes wait while recording.
These are cooperative checkpoints, not preemption of an already-running native
compression, filesystem or USB operation.

After a recording, inspect `recording_metadata.capture_io` in the published
`source_manifest.json` (or `metadata.json` before publication):

- `source_frame_id_gaps`: missing device frame IDs observed at recording ingress.
  This establishes missing SDK delivery, not whether USB, firmware, SDK buffering
  or delayed application polling caused it.
- `overflow`: samples rejected by the local write queue, by source.
- `camera_bytes`: accepted MJPEG payload bytes, by camera. Sum and divide by
  episode duration to estimate sustained recording payload throughput.
- `queue_peak` and `max_queue_wait_ms`: local write backlog.
- `max_write_ms_by_source`: worst writer call duration, including serialization,
  lock waits and buffered file writes. It is not a physical disk latency measure.
- `write_attempts`: writer dispatch count, not a guarantee of successful writes.
- `worker_failures`: exceptions escaping a writer call. Also inspect
  `recording_error` and actual saved frame counts for internally caught errors.

Connection-cumulative `camera_drops` must not be interpreted as episode counts.
Keep the 90% warning threshold; changing it does not prevent missing frames.

For hardware verification, compare equal-duration recordings with uploads paused,
first without browser preview, then with preview. Use a direct USB 3 port and a
local SSD, close other camera applications, and retain each published manifest.
Only claim an improvement after comparing device gaps, queue overflow and saved
frame counts. Do not fill missing frames by duplication or interpolation.
