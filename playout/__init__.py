"""Continuous segment-stitching playout engine.

Two stages:
  asset_pipeline.normalize_asset() - transcode any source file into uniform
      720p25 HLS .ts segments with the channel DOG (and optional ident text)
      burned in. Cached by content hash so each asset is only encoded once.
  director.Channel - stitch normalized assets into a single continuous HLS
      timeline (one playlist, discontinuity markers at every asset boundary,
      wall-clock live edge) so playout never restarts the encoder or tears
      the stream between programmes, idents and adverts.
"""
