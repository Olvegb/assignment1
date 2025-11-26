#!/usr/bin/env python3

import rclpy
from rclpy.node import Node

import numpy as np
import cv2

from sensor_msgs.msg import CompressedImage
from geometry_msgs.msg import Twist
from aruco_opencv_msgs.msg import ArucoDetection

VERBOSE = False


class ImageFeature(Node):
    def __init__(self):
        super().__init__('image_feature')

        # Publishers
        self.image_pub = self.create_publisher(
            CompressedImage,
            '/output/image_raw/compressed',
            1
        )
        self.vel_pub = self.create_publisher(
            Twist,
            '/cmd_vel',
            1
        )

        # Subscribers
        self.image_sub = self.create_subscription(
            CompressedImage,
            '/camera/image/compressed',
            self.image_callback,
            1
        )

        self.aruco_sub = self.create_subscription(
            ArucoDetection,
            '/aruco_detections',
            self.aruco_callback,
            10
        )

        # OpenCV-vindu
        cv2.namedWindow('window', cv2.WINDOW_AUTOSIZE)

        # Lagring av detekte markører: {id: pose}
        # pose = geometry_msgs/Pose
        self.detected_markers = {}  # marker_id -> pose

        # State machine
        self.state = 'scan'  # 'scan', 'go_to_marker', 'hold_marker', 'done'
        self.scan_duration = 15.0  # sekunder å spinne og samle ID-er
        self.scan_start_time = self.get_clock().now()

        self.marker_order = []   # sortert liste med marker IDs
        self.current_index = 0   # hvilken ID i marker_order vi er på
        self.hold_start_time = None  # tid vi begynte å holde en marker
        self.hold_duration = 5.0  # sekunder å holde per marker

        # For debug / overlay
        self.last_image = None   # siste kamera-bilde

        # Timer som styrer bevegelsen (twist)
        self.control_timer = self.create_timer(0.1, self.control_loop)

        self.get_logger().info(
            'ImageFeature node started. Subscribed to /camera/image/compressed and /aruco_detections'
        )

    # ====== CALLBACK: kamera-bilde ======
    def image_callback(self, ros_data: CompressedImage):
        """Callback for incoming compressed images"""
        if VERBOSE:
            self.get_logger().info(f'Received image of type: {ros_data.format}')

        # Convert ROS2 CompressedImage to OpenCV
        np_arr = np.frombuffer(ros_data.data, np.uint8)
        image_np = cv2.imdecode(np_arr, cv2.IMREAD_COLOR)

        # Lagre siste bilde for bruk i visning / overlay
        self.last_image = image_np.copy()

        # Tegn litt info på bildet
        h, w, _ = image_np.shape
        center = (w // 2, h // 2)

        # Sikte-sirkel i midten, der vi "vil" ha markøren
        cv2.circle(image_np, center, 20, (0, 255, 255), 2)

        # Tekst om state
        cv2.putText(
            image_np,
            f"State: {self.state}",
            (10, 30),
            cv2.FONT_HERSHEY_SIMPLEX,
            0.8,
            (0, 255, 0),
            2,
        )

        # Hvis vi har target marker, vis ID-en
        target_id = self.get_current_target_id()
        if target_id is not None:
            cv2.putText(
                image_np,
                f"Target marker ID: {target_id}",
                (10, 60),
                cv2.FONT_HERSHEY_SIMPLEX,
                0.8,
                (0, 255, 255),
                2,
            )

        # Show processed image
        cv2.imshow('window', image_np)
        cv2.waitKey(1)

        # Publish processed image as compressed
        compressed_msg = CompressedImage()
        compressed_msg.header = ros_data.header
        compressed_msg.format = "jpeg"
        compressed_msg.data = np.array(cv2.imencode('.jpg', image_np)[1]).tobytes()
        self.image_pub.publish(compressed_msg)

    # ====== CALLBACK: ArUco-detections ======
    def aruco_callback(self, msg: ArucoDetection):
        """Lagrer alle markører vi ser, med siste pose"""
        # msg.markers er en liste av MarkerPose
        for m in msg.markers:
            self.detected_markers[m.marker_id] = m.pose

    # ====== Hjelpefunksjon ======
    def get_current_target_id(self):
        if self.state in ('go_to_marker', 'hold_marker', 'done') and \
                0 <= self.current_index < len(self.marker_order):
            return self.marker_order[self.current_index]
        return None

    # ====== Kontroll-loop: bestemmer twist basert på state ======
    def control_loop(self):
        now = self.get_clock().now().nanoseconds / 1e9  # sekunder (float)
        twist = Twist()

        # --- STATE: SCAN ---
        if self.state == 'scan':
            elapsed = now - (self.scan_start_time.nanoseconds / 1e9)
            # Roter konstant mens vi "scanner" rommet
            twist.angular.z = 0.5

            if elapsed >= self.scan_duration:
                # Ferdig å scanne -> lag sortert liste med IDs
                if len(self.detected_markers) == 0:
                    self.get_logger().warn("Ingen markører funnet under scanning. Fortsetter å scanne.")
                    # restart scan
                    self.scan_start_time = self.get_clock().now()
                else:
                    self.marker_order = sorted(self.detected_markers.keys())
                    self.current_index = 0
                    self.state = 'go_to_marker'
                    self.get_logger().info(f"Scan ferdig. Fant markører: {self.marker_order}")
                    twist.angular.z = 0.0  # stopp et øyeblikk

        # --- STATE: GO_TO_MARKER ---
        elif self.state == 'go_to_marker':
            target_id = self.get_current_target_id()
            if target_id is None:
                # Ingen flere markører
                self.get_logger().info("Alle markører besøkt. Stopp.")
                self.state = 'done'
                twist.angular.z = 0.0
            else:
                # Har vi pose for denne markøren?
                if target_id not in self.detected_markers:
                    # Ikke sett denne markøren nylig -> roter rolig for å lete
                    twist.angular.z = 0.3
                else:
                    pose = self.detected_markers[target_id]
                    # Antar kamera-frame: z frem, x høyre
                    x = pose.position.x
                    z = pose.position.z if pose.position.z != 0.0 else 1e-6

                    # Yaw-feil ~ vinkel mellom z-aksen og (x,z)
                    yaw_error = np.arctan2(x, z)  # radianer
                    k = 1.0  # gain
                    twist.angular.z = -k * yaw_error

                    # Hvis nesten rett på (liten yaw-feil) -> gå til hold-state
                    if abs(yaw_error) < 0.05:  # ca 3 grader
                        self.get_logger().info(f"Sentret på marker {target_id}. Holder posisjon i {self.hold_duration} s")
                        self.state = 'hold_marker'
                        self.hold_start_time = now
                        twist.angular.z = 0.0

        # --- STATE: HOLD_MARKER ---
        elif self.state == 'hold_marker':
            # Bare hold rolig (ingen rotasjon)
            twist.angular.z = 0.0
            if self.hold_start_time is None:
                self.hold_start_time = now

            if now - self.hold_start_time >= self.hold_duration:
                # Videre til neste markør
                self.current_index += 1
                if self.current_index >= len(self.marker_order):
                    self.get_logger().info("Alle markører er besøkt og holdt. Stopp.")
                    self.state = 'done'
                else:
                    next_id = self.marker_order[self.current_index]
                    self.get_logger().info(f"Går til neste marker med ID {next_id}")
                    self.state = 'go_to_marker'

        # --- STATE: DONE ---
        elif self.state == 'done':
            twist.angular.z = 0.0  # stå stille

        # Publiser twist i alle tilfeller
        self.vel_pub.publish(twist)


def main(args=None):
    rclpy.init(args=args)
    node = ImageFeature()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        node.get_logger().info("Shutting down ImageFeature node")
    finally:
        node.destroy_node()
        cv2.destroyAllWindows()
        rclpy.shutdown()


if __name__ == '__main__':
    main()
