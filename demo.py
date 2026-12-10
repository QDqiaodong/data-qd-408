from io import BytesIO
from bdf import FontError, load, render
from sample import FONT


def main():
    picture = render(load(BytesIO(FONT)), 'AB', 7, 5, 3)
    assert picture == ('.......', '#......', '.#.....', '##..##.', '....#..')
    print('\n'.join(picture))
    try:
        load(BytesIO(FONT.replace(b'40\n', b'41\n')))
    except FontError as error:
        print('Invalid glyph rejected:', error)
    else:
        raise AssertionError('bad padding accepted')


if __name__ == '__main__':
    main()
