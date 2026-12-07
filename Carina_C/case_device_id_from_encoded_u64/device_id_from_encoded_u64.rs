macro_rules! define_ranged_integer {
    ($visibility: vis, $name: ident, $type: ty) => {
        #[derive(Clone, Copy, Debug, Eq, Ord, PartialEq, PartialOrd)]
        $visibility struct $name<const MIN: $type, const MAX: $type>($type);

        impl<const MIN: $type, const MAX: $type> $name<MIN, MAX> {
            $visibility const fn get(self) -> $type {
                self.0
            }
        }

        impl<const MIN: $type, const MAX: $type> TryFrom<$type> for $name<MIN, MAX> {
            type Error = &'static str;

            fn try_from(value: $type) -> Result<Self, Self::Error> {
                if value < MIN || value > MAX {
                    Err("Initialized with out-of-range value.")
                } else {
                    Ok(Self(value))
                }
            }
        }
    };
}

define_ranged_integer!(pub, RangedU16, u16);
define_ranged_integer!(pub, RangedU32, u32);

const MAX_MAJOR_ID: u16 = 0x0fff;
const MAX_MINOR_ID: u32 = 0x000f_ffff;

pub type MajorId = RangedU16<0, MAX_MAJOR_ID>;
pub type MinorId = RangedU32<0, MAX_MINOR_ID>;

#[derive(Clone, Copy, Debug, Eq, PartialEq, Hash, PartialOrd, Ord)]
pub struct DeviceId(u32);

impl DeviceId {
    pub const fn new(major: MajorId, minor: MinorId) -> Self {
        Self(((major.get() as u32) << 20) | minor.get())
    }

    pub fn from_encoded_u64(raw: u64) -> Option<Self> {
        let (major, minor) = decode_device_numbers(raw);
        let major = MajorId::try_from(major as u16).ok()?;
        let minor = MinorId::try_from(minor).ok()?;
        Some(Self::new(major, minor))
    }
}

pub fn decode_device_numbers(raw: u64) -> (u32, u32) {
    let major = ((raw >> 32) & 0xffff_f000 | (raw >> 8) & 0x0000_0fff) as u32;
    let minor = ((raw >> 12) & 0xffff_ff00 | raw & 0x0000_00ff) as u32;
    (major, minor)
}
