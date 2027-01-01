"""A rolling news channel that runs by itself.

desk.py     what the news is: its settings, the feeds, which stories to run and their words
weather.py  the forecast for its map, and what is said over it
pages.py    what each thing looks like, moment by moment; draw.py makes the film of one
studio.py   has each page read and drawn, once, and puts a half hour together from them
wheel.py    the channel's day: which half hours are news and which a special report
strip.py    the latest headlines and the time along the bottom, live on the screen

Nothing is made at the moment it is wanted. A story is a page with music under it until
the newsreader has recorded it, so there is a bulletin within minutes of switching on and
it gets better as the Pi finds time. Feeds that stop answering leave yesterday's news on,
marked with its time, and never a gap.
"""
