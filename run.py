from exit_radar.server import main

if __name__ == '__main__':
    import multiprocessing
    multiprocessing.freeze_support()
    main()
