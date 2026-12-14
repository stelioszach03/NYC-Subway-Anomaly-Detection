"""Read Mercury timing fields on each first archive receipt, without exposing text or IDs.

Field numbers follow the MTA public Mercury extension (Alert field 1001).
https://www.mta.info/developers
"""

from google.protobuf import descriptor_pb2, descriptor_pool, message_factory
from google.protobuf.unknown_fields import UnknownFieldSet
from google.transit import gtfs_realtime_pb2 as gtfs


def _make_parser():
    pool = descriptor_pool.DescriptorPool()
    pool.AddSerializedFile(gtfs.DESCRIPTOR.serialized_pb)
    f = descriptor_pb2.FileDescriptorProto(name="mercury-read.proto", package="study", syntax="proto2")
    f.dependency.append(gtfs.DESCRIPTOR.name)
    m = f.message_type.add(name="MercurySubset")
    for number, name, t in (
        (1, "created_at", 4),
        (2, "updated_at", 4),
        (3, "alert_type", 9),
        (10, "affected_stations", 11),
    ):
        field = m.field.add(number=number, name=name, type=t, label=3 if t == 11 else 1)
        if t == 11:
            field.type_name = ".transit_realtime.EntitySelector"
    pool.Add(f)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("study.MercurySubset"))


Mercury = _make_parser()


def extract(alert):
    ext = [x.data for x in UnknownFieldSet(alert) if x.field_number == 1001 and x.wire_type == 2]
    if len(ext) != 1:
        return None
    return Mercury.FromString(ext[0])
