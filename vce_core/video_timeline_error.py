class VideoTimelineError(ValueError):
    def __init__(self, reason, message, **measurements):
        super().__init__(message)
        self.reason = reason
        self.measurements = measurements
