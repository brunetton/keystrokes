<div align="center">

![icon](data/icons/128.png)

</div>

**Fork notice**

This is a fork of [hezral/keystrokes](https://github.com/hezral/keystrokes),
a project that no longer seemed to be maintained. The original idea, the name and
the screenshots below come from Adi Hezral; this fork picks the project back up for
my own use.

If you like what i make, it would really be nice to have someone buy me a pear juice
<div align="center">
<script type='text/javascript' src='https://storage.ko-fi.com/cdn/widget/Widget_2.js'></script><script type='text/javascript'>kofiwidget2.init('Buy me a pear juice 😍', '#72a4f2', 'X4P32C43K7');kofiwidget2.draw();</script>
</div>

### Simple on-screen keyboard and mouse keystrokes display

| ![Screenshot](data/screenshot-01.png?raw=true) | ![Screenshot](data/screenshot-02.png?raw=true) |
|------------------------------------------|-----------------------------------------|

# Installation

## Build using flatpak
* requires that you have flatpak-builder installed
* flatpak enabled
* flathub remote enabled

```
flatpak-builder --user --force-clean --install build-dir com.github.hezral.keystrokes.yml
```

### Build using meson 
Ensure you have these dependencies installed

* python3
* python3-gi
* libgranite-dev
* python-xlib
* pynput

Download the updated source [here](https://github.com/hezral/keystrokes/archive/master.zip), or use git:
```bash
git clone https://github.com/hezral/keystrokes.git
cd clips
meson build --prefix=/usr
cd build
ninja build
sudo ninja install
```
The desktop launcher should show up on the application launcher for your desktop environment
if it doesn't, try running
```
com.github.hezral.keystrokes
```

# Thanks/Credits
- [Adi Hezral](https://github.com/hezral) — original author of Keystrokes ([upstream repository](https://github.com/hezral/keystrokes))
- [ElementaryPython](https://github.com/mirkobrombin/ElementaryPython) This started me off on coding with Python and GTK
- [Lazka's PyGObject API Reference](https://https://lazka.github.io) The best documentation site for coding with Python and GTK