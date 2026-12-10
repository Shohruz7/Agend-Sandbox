# A broken config file is silently ignored

If the config file has a JSON syntax error, `load_config` quietly returns the defaults,
so the app starts with settings nobody asked for:

```python
>>> open("app.json", "w").write('{\n  "workers": 8,\n  "debug": tru\n}\n')
>>> load_config("app.json")
{'name': 'app', 'workers': 4, 'debug': False}
```

A broken file should raise `ConfigError`, and the message should say which line is
wrong (line 3 here). A missing file should still give the defaults.
