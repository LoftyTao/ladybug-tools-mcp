"""Fairyfly-Next THERM configurations.

Import this into every module where access configurations are needed.

Usage:

.. code-block:: python

    from fairyfly_next_therm.config import folders
    print(folders.lbnl_data_path)
    folders.lbnl_data_path = "C:/Users/Person/LBNL"
"""
import os
import json
import pkgutil


class Folders(object):
    """Fairyfly-Next THERM folders.

    Args:
        config_file: The path to the config.json file from which folders are loaded.
            If None, the config.json module included in this package will be used.
            Default: None.
        mute: If False, the paths to the various folders will be printed as they
            are found. If True, no printing will occur upon initialization of this
            class. Default: True.

    Properties:
        * therm_path
        * therm_exe
        * therm_version
        * therm_version_str
        * lbnl_data_path
        * therm_settings_path
        * therm_lib_path
        * material_lib_file
        * gas_lib_file
        * bc_steady_state_lib_file
        * user_material_folder
        * user_gas_folder
        * user_steady_state_folder
        * config_file
        * mute
    """
    THERM_VERSION = (8, 1, 30, 0)

    def __init__(self, config_file=None, mute=True):
        self.mute = bool(mute)  # set the mute value
        self.config_file = config_file  # load paths from the config JSON file

    @property
    def therm_path(self):
        """Get or set an optional path to a Therm installation folder."""
        return self._therm_path

    @therm_path.setter
    def therm_path(self, t_path):
        exe_name = 'THERM{}.exe'.format(self.THERM_VERSION[0])
        therm_exe_file = os.path.join(t_path, exe_name) if t_path else None

        if t_path and os.path.isfile(therm_exe_file):
            self._therm_path = t_path
            self._therm_exe = therm_exe_file
            self._therm_version = self.THERM_VERSION
            self._therm_version_str = '.'.join(str(i) for i in self.THERM_VERSION)
            if not self.mute:
                print("Path to Therm is set to: %s" % self._therm_path)
        else:
            if t_path and os.path.isdir(t_path):
                self._therm_path = t_path
            else:
                if t_path:
                    msg = '{} is not a valid path to a Therm installation.'.format(t_path)
                    print(msg)
                self._therm_path = None
            self._therm_exe = None
            self._therm_version = None
            self._therm_version_str = None

    @property
    def therm_exe(self):
        """Get the path to Therm executable, or None if not configured."""
        return self._therm_exe

    @property
    def therm_version(self):
        """Get a tuple for the version of therm (eg. (8, 1, 30, 0)), or None."""
        return self._therm_version

    @property
    def therm_version_str(self):
        """Get text for the full version of therm (eg. "8.1.30.0"), or None."""
        return self._therm_version_str

    @property
    def lbnl_data_path(self):
        """Get or set the path to the folder containing LBNL XML libraries."""
        return self._lbnl_data_path

    @lbnl_data_path.setter
    def lbnl_data_path(self, path):
        if path and os.path.isdir(path):
            self._lbnl_data_path = path
            self._therm_settings_path = self._check_therm_settings(path)
            self._material_lib_file = self._check_therm_lib_file(path, 'Materials.xml')
            self._gas_lib_file = self._check_therm_lib_file(path, 'Gases.xml')
            self._bc_steady_state_lib_file = self._check_therm_lib_file(
                path, 'BoundaryConditionsSteadyState.xml')
            if not self.mute:
                print('Path to LBNL data is set to: {}'.format(self._lbnl_data_path))
        else:
            if path:
                msg = '{} is not a valid path to a LBNL data folder.'.format(path)
                print(msg)
            self._lbnl_data_path = None
            self._therm_settings_path = None
            self._material_lib_file = None
            self._gas_lib_file = None
            self._bc_steady_state_lib_file = None

    @property
    def therm_settings_path(self):
        """Get the path to the .ini file with THERM settings, or None."""
        return self._therm_settings_path

    @property
    def therm_lib_path(self):
        """Get or set the path to the folder from which therm materials are loaded."""
        return self._therm_lib_path

    @therm_lib_path.setter
    def therm_lib_path(self, path):
        if not path:  # check the default locations of the template library
            path = self._find_therm_lib()

        if path and os.path.isdir(path):
            self._therm_lib_path = path
            mat_dir = os.path.join(path, 'materials')
            gas_dir = os.path.join(path, 'gases')
            bc_dir = os.path.join(path, 'conditions')
            self._user_material_folder = mat_dir if os.path.isdir(mat_dir) else None
            self._user_gas_folder = gas_dir if os.path.isdir(gas_dir) else None
            self._user_steady_state_folder = bc_dir if os.path.isdir(bc_dir) else None
            if not self.mute:
                print('Path to THERM library is set to: {}'.format(self._therm_lib_path))
        else:
            if path:
                msg = '{} is not a valid path to a THERM standards library.'.format(path)
                print(msg)
            self._therm_lib_path = None
            self._user_material_folder = None
            self._user_gas_folder = None
            self._user_steady_state_folder = None

    @property
    def material_lib_file(self):
        """Get the path to the material library file."""
        return self._material_lib_file

    @property
    def gas_lib_file(self):
        """Get the path to the gas library file."""
        return self._gas_lib_file

    @property
    def bc_steady_state_lib_file(self):
        """Get the path to the steady state condition library file."""
        return self._bc_steady_state_lib_file

    @property
    def user_material_folder(self):
        """Get the path to the user material library folder."""
        return self._user_material_folder

    @property
    def user_gas_folder(self):
        """Get the path to the user gas library folder."""
        return self._user_gas_folder

    @property
    def user_steady_state_folder(self):
        """Get the path to the user steady state condition library folder."""
        return self._user_steady_state_folder

    @property
    def config_file(self):
        """Get or set the path to the config.json file from which folders are loaded.

        Setting this to None will result in using the config.json module included
        in this package.
        """
        return self._config_file

    @config_file.setter
    def config_file(self, cfg):
        if cfg is None:
            cfg = os.path.join(os.path.dirname(__file__), 'config.json')
        self._load_from_file(cfg)
        self._config_file = cfg

    def _load_from_file(self, file_path):
        """Set all of the properties of this object from a config JSON file.

        Args:
            file_path: Path to a JSON file containing the file paths. A sample of this
                JSON is the config.json file within this package.
        """
        assert os.path.isfile(str(file_path)), \
            ValueError('No file found at {}'.format(file_path))

        default_path = {
            "therm_path": r'',
            "lbnl_data_path": r'',
            "therm_lib_path": r''
        }

        with open(file_path, 'r') as cfg:
            try:
                paths = json.load(cfg)
            except Exception as e:
                print('Failed to load paths from {}.\n{}'.format(file_path, e))
            else:
                for key, p in paths.items():
                    if not key.startswith('__') and key in default_path and p.strip():
                        default_path[key] = p.strip()

        self.therm_path = default_path["therm_path"]
        self.lbnl_data_path = default_path["lbnl_data_path"]
        self.therm_lib_path = default_path["therm_lib_path"]

    @staticmethod
    def _check_therm_settings(path):
        """Check that a settings file exists within the LBNL data folder."""
        if not path:
            return None
        major, minor, _, _ = Folders.THERM_VERSION
        settings_dir = os.path.join(path, 'Settings')
        set_file = os.path.join(settings_dir, 'therm{}.{}.ini'.format(major, minor))
        if os.path.isfile(set_file):
            return set_file

    @staticmethod
    def _find_therm_lib():
        """Find the user standards folder in its default location."""
        app_folder = os.getenv('APPDATA')
        if app_folder is not None:
            lib_folder = os.path.join(app_folder, 'ladybug_tools', 'standards', 'therm')
            if os.path.isdir(lib_folder):
                return lib_folder
        for finder, name, ispkg in pkgutil.iter_modules():
            if name == 'fairyfly_therm_standards':
                lib_folder = os.path.join(finder.path, name)
                if os.path.isdir(lib_folder):
                    return lib_folder

    @staticmethod
    def _check_therm_lib_file(path, lib_file):
        """Check that an XML file exists within the LBNL therm library."""
        if not path:
            return None
        major, minor, _, _ = Folders.THERM_VERSION
        lib_path = os.path.join(path, 'THERM{}.{}/lib'.format(major, minor), lib_file)
        if os.path.isfile(lib_path):
            return lib_path


"""Object possessing all key folders within the configuration."""
folders = Folders(mute=True)
