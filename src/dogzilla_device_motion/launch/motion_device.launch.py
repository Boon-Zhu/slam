from dataclasses import asdict

from dogzilla_device_motion.settings import Settings
from launch import LaunchDescription
from launch.actions import DeclareLaunchArgument
from launch.substitutions import LaunchConfiguration
from launch_ros.actions import Node
from launch_ros.parameter_descriptions import ParameterValue

DEFAULTS = asdict(Settings())


def generate_launch_description():
    arguments = [
        DeclareLaunchArgument(k, default_value=str(v)) for k, v in DEFAULTS.items()
    ]
    return LaunchDescription(
        arguments
        + [
            Node(
                package="dogzilla_device_motion",
                executable="motion_device",
                namespace="motion",
                output="screen",
                parameters=[
                    {
                        k: ParameterValue(LaunchConfiguration(k), value_type=type(v))
                        for k, v in DEFAULTS.items()
                    }
                ],
            )
        ]
    )
